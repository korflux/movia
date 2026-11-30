"""Testes da full e da preview com `audio_tracks[]` (phase 17, passo 3: A4, A5, A6, A7, A8, A11 e A12).

Fontes geradas pelo FFmpeg num trabalho temporário `tmp-audio-tracks-render-<uuid4>` por teste, removido por
`remove_tree`; nada do projeto é simulado. A medição é de fora, sobre o MP4 publicado: RMS por janela (PCM f32 decodificado)
para A4 a A6, `ebur128` a 192 kHz para LUFS e pico real (A7 e A8), e PCM com e sem janelas de decode para A11. A12 confere o
grafo (a igualdade byte a byte com a 2.8.0 está nos hashes de `tests/test_loudness.py`).

Referência de nível: o RMS da própria fonte de tom decodificada pelo mesmo caminho, então a asserção compara ganho relativo
(dB) e não depende de suposição sobre o upmix de canal nem sobre a amplitude.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from array import array
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from uuid import uuid4

from editor import dependencies
from editor.plan.validation import load_validated_plan
from editor.render.ffmpeg_graph import build_ffmpeg_graph, build_review_audio_graph
from editor.render.full import render_full
from editor.render.preview import render_preview
from tests.support import remove_tree, require_tools, without_position_retiming
from tests.test_decode_windows import create_gop_source, graph_arguments, output_pcm, windows_disabled
from tests.test_full_render import approve_workflow, run_module, true_peak_dbfs
from tests.test_loudness import ebur128_metrics


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_RATE = 48_000
TONE_SECONDS = 10.0
TOLERANCE_DB = 1.0
NO_PROCESSING = {"normalize_loudness": False, "target_lufs": -16, "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False}


def run_ffmpeg(arguments: list[str]) -> bytes:
    """Executa o FFmpeg local e devolve o `stdout`; falha com o `stderr` quando o código de saída não é zero."""

    result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *arguments], capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def create_tone(path: Path) -> None:
    """Gera `tone.wav` (PCM 16 bits estéreo, 48 kHz): seno de 440 Hz de amplitude 0,25, o mesmo nos dois canais."""

    run_ffmpeg(
        [
            "-f", "lavfi", "-i", f"aevalsrc=0.25*sin(2*PI*440*t)|0.25*sin(2*PI*440*t):s={SAMPLE_RATE}:d={TONE_SECONDS:g}",
            "-c:a", "pcm_s16le", "-y", str(path),
        ]
    )


def create_cut_source(path: Path) -> None:
    """Gera `cut.mp4` (H.264 160x90 a 25 quadros) com áudio AAC estéreo em silêncio, para o vídeo dos segmentos."""

    run_ffmpeg(
        [
            "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=25:duration={TONE_SECONDS:g}",
            "-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo",
            "-t", f"{TONE_SECONDS:g}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-y", str(path),
        ]
    )


def pcm_floats(path: Path) -> array:
    """Áudio do arquivo decodificado em f32 estéreo a 48 kHz, como `array('f')` intercalado."""

    samples = array("f")
    samples.frombytes(run_ffmpeg(["-i", str(path), "-map", "0:a:0", "-ac", "2", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"]))
    return samples


def rms_db(samples: array, start_s: float, end_s: float) -> float:
    """Nível RMS em dBFS do trecho `[start_s, end_s)` do PCM intercalado (-200 para silêncio total)."""

    window = samples[int(round(start_s * SAMPLE_RATE)) * 2 : int(round(end_s * SAMPLE_RATE)) * 2]
    energy = sum(value * value for value in window) / max(1, len(window))
    return 10 * math.log10(energy) if energy > 0 else -200.0


def segment(source_id: str, in_s: float, out_s: float, mode: str = "keep") -> dict[str, object]:
    """Segmento de `cut.mp4` com o áudio do próprio vídeo (`keep`, em silêncio) ou `mute`."""

    tracks = [{"source_id": source_id, "in_s": in_s, "out_s": out_s, "gain_db": 0}] if mode == "keep" else []
    return {
        "video": {"source_id": source_id, "in_s": in_s, "out_s": out_s, "fit": "preserve"},
        "audio": {"mode": mode, "tracks": tracks},
    }


def plan(segments: list[dict[str, object]], tracks: list[dict[str, object]], processing: dict[str, object] | None = None) -> dict[str, object]:
    """Plano com `cut.mp4` (vídeo) e `tone.wav` (áudio, só para as trilhas) e as trilhas dadas."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "cut", "kind": "video", "path": "sources/cut.mp4"},
            {"id": "tone", "kind": "audio", "path": "sources/tone.wav"},
        ],
        "segments": segments,
        "cuts": [],
        "layers": [],
        "audio_processing": processing or NO_PROCESSING,
        "audio_tracks": tracks,
    }


def tone_track(start_s: float, end_s: float, **changes: object) -> dict[str, object]:
    """Trilha de música do tom de 10 s, de `start_s` a `end_s` na timeline."""

    return {"source_id": "tone", "role": "music", "start_s": start_s, "end_s": end_s, **changes}


@contextmanager
def workdir_with(document: dict[str, object]) -> Iterator[Path]:
    """Trabalho temporário com as fontes geradas e o plano dado; removido ao sair."""

    path = PROJECT_ROOT / f"tmp-audio-tracks-render-{uuid4().hex}"
    (path / "sources").mkdir(parents=True)
    try:
        create_tone(path / "sources" / "tone.wav")
        create_cut_source(path / "sources" / "cut.mp4")
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


def graph_pcm(workdir: Path, graph: object, validation: dict[str, object], filter_complex: str) -> bytes:
    """PCM `s16le` do rótulo de áudio de `graph` executado com o texto `filter_complex` e as entradas reais do render."""

    filter_option = dependencies.ffmpeg_filter_option()
    arguments = graph_arguments(graph, validation)  # type: ignore[arg-type]
    script = workdir / f"filter-{uuid4().hex}.txt"
    script.write_bytes(filter_complex.encode("utf-8"))
    command = [
        "ffmpeg", *arguments[: arguments.index(filter_option)], filter_option, str(script),
        "-map", f"[{graph.audio_label}]", "-f", "s16le", "pipe:1",  # type: ignore[attr-defined]
        "-map", f"[{graph.video_label}]", "-f", "null", os.devnull,  # type: ignore[attr-defined]
    ]
    result = subprocess.run(command, capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def render_full_cli(workdir: Path) -> dict[str, object]:
    """Aprova e renderiza a full pela CLI real; devolve o envelope de sucesso."""

    approve_workflow(workdir)
    result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
    if result.returncode != 0:
        raise AssertionError(f"full não publicada: {result.stderr}\n{result.stdout}")
    return json.loads(result.stdout)


class AudioTracksRenderTests(unittest.TestCase):
    """A full real com trilhas, medida de fora."""

    reference_db: float

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe e mede o nível de referência do tom (RMS da fonte decodificada)."""

        require_tools("ffmpeg", "ffprobe")
        with workdir_with(plan([segment("cut", 0, 1)], [])) as workdir:
            cls.reference_db = rms_db(pcm_floats(workdir / "sources" / "tone.wav"), 1.0, 9.0)

    def assert_level(self, samples: array, start_s: float, end_s: float, expected_db: float, label: str) -> None:
        """O RMS do trecho fica a até 1 dB do nível esperado, dado relativo à referência do tom."""

        measured = rms_db(samples, start_s, end_s)
        self.assertAlmostEqual(measured, self.reference_db + expected_db, delta=TOLERANCE_DB, msg=f"{label}: {measured:.2f} dBFS")

    def test_a4_trilha_de_2_a_8_s_atravessa_os_cortes_e_o_segmento_mute(self) -> None:
        """A4: a música de 2 s a 8 s toca nos três segmentos (um `mute`) e fica em silêncio fora do intervalo."""

        segments = [segment("cut", 0, 3), segment("cut", 3, 6, "mute"), segment("cut", 6, 9)]
        with workdir_with(plan(segments, [tone_track(2, 8)])) as workdir:
            render_full_cli(workdir)
            samples = pcm_floats(workdir / "full.mp4")

        for start in (2.0, 2.5, 3.0, 4.0, 5.0, 5.5, 6.0, 7.0, 7.5):
            self.assert_level(samples, start, start + 0.5, 0.0, f"música em {start}")
        for start in (0.0, 0.5, 1.0, 8.5):
            self.assertLess(rms_db(samples, start, start + 0.5), self.reference_db - 40, f"silêncio em {start}")
        self.assertLess(rms_db(samples, 1.8, 1.9), self.reference_db - 30, "silêncio logo antes de 2 s")
        self.assert_level(samples, 2.1, 2.2, 0.0, "música logo depois de 2 s")
        self.assert_level(samples, 7.8, 7.9, 0.0, "música logo antes de 8 s")
        self.assertLess(rms_db(samples, 8.1, 8.2), self.reference_db - 30, "silêncio logo depois de 8 s")

    def test_trilhas_sob_segmentos_mute_iniciais_seguidos_de_keep_tocam_no_lugar(self) -> None:
        """Regressão do áudio inicial descartado: os primeiros segmentos `mute`, o som do começo só nas trilhas e depois
        segmentos `keep`. No FFmpeg 9.0.1 o silêncio que o `adelay` põe na frente sai sem timestamp, e o `atrim` global
        jogava fora o começo: a full saía com o áudio curto, o primeiro `keep` em t=0 e as trilhas mudas. O
        posicionamento refaz o timestamp pela contagem de amostras (`_position_audio_group`)."""

        segments = [segment("cut", 0, 2, "mute"), segment("cut", 2, 4, "mute"), segment("cut", 5, 7), segment("cut", 7, 9)]
        tracks = [tone_track(0, 4), tone_track(1, 3, gain_points=[{"t_s": 0, "gain_db": 0}, {"t_s": 2, "gain_db": 0}])]
        with workdir_with(plan(segments, tracks)) as workdir:
            render_full_cli(workdir)
            samples = pcm_floats(workdir / "full.mp4")

        self.assertAlmostEqual(len(samples) / 2 / SAMPLE_RATE, 8.0, delta=0.05, msg="o áudio cobre a timeline inteira")
        for start in (0.2, 0.5, 3.4):
            self.assert_level(samples, start, start + 0.4, 0.0, f"só a primeira trilha em {start}")
        # As duas trilhas somadas em fase dobram a amplitude: +6 dB.
        for start in (1.2, 2.0, 2.5):
            self.assert_level(samples, start, start + 0.4, 6.0, f"as duas trilhas em {start}")
        for start in (4.2, 5.5, 7.0):
            self.assertLess(rms_db(samples, start, start + 0.5), self.reference_db - 40, f"áudio do keep (silêncio) em {start}")

    def test_timestamp_refeito_no_posicionamento_nao_muda_as_amostras_onde_o_grafo_antigo_acertava(self) -> None:
        """O `asetpts` depois do `adelay` (2.16.1) só corrige o timestamp: num plano em que o grafo antigo já posicionava
        certo (grupos e trilhas atrasados, um `mute` no meio, com e sem janelas de decode), o PCM do grafo novo é byte a
        byte o do texto antigo (`without_position_retiming`), que os goldens das versões anteriores continuam conferindo."""

        segments = [segment("cut", 0, 3), segment("cut", 3, 6, "mute"), segment("cut", 6, 9)]
        with workdir_with(plan(segments, [tone_track(2, 8), tone_track(4, 7, gain_db=-6)])) as workdir:
            document, validation = load_validated_plan(workdir)
            for windows in (False, True):
                graph = build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90, windows=windows)
                self.assertIn(",asetpts=round(N/SR/TB)[apos", graph.filter_complex)
                legacy = without_position_retiming(graph.filter_complex)
                self.assertNotEqual(legacy, graph.filter_complex)
                with self.subTest(janelas=windows):
                    current = graph_pcm(workdir, graph, validation, graph.filter_complex)
                    # 9 s de estéreo s16le a 48 kHz: a comparação nunca é entre saídas vazias.
                    self.assertEqual(len(current), 9 * SAMPLE_RATE * 4)
                    self.assertEqual(current, graph_pcm(workdir, graph, validation, legacy))

    def test_a5_fades_lineares_de_1_s_no_inicio_e_no_fim(self) -> None:
        """A5: com `fade_in_s` e `fade_out_s` de 1 s numa trilha de 6 s o RMS sobe, fica estável e cai, na curva linear."""

        with workdir_with(plan([segment("cut", 0, 6, "mute")], [tone_track(0, 6, fade_in_s=1, fade_out_s=1)])) as workdir:
            render_full_cli(workdir)
            samples = pcm_floats(workdir / "full.mp4")

        def gain_squared(start: float, end: float) -> float:
            """Média de g(t)^2 no trecho, com g linear de 0 a 1 no primeiro segundo e de 1 a 0 no último."""

            steps = [start + (end - start) * (index + 0.5) / 500 for index in range(500)]
            return sum(min(1.0, step, 6 - step) ** 2 for step in steps) / 500

        for start in (0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 5.5):
            expected = 10 * math.log10(gain_squared(start, start + 0.5))
            self.assert_level(samples, start, start + 0.5, expected, f"janela {start}")
        middle = [rms_db(samples, start, start + 0.5) for start in (1.0, 2.0, 3.0, 4.0)]
        self.assertLess(max(middle) - min(middle), 0.5, "o meio da trilha fica estável")

    def test_a6_pontos_de_ganho_seguem_a_curva_linear_em_db(self) -> None:
        """A6: trilha de 4 s, ganho 0 e pontos (1, 0) e (3, -12): 0,5 s em 0 dB, 2 s em -6 dB, 3,5 s em -12 dB."""

        points = [{"t_s": 1, "gain_db": 0}, {"t_s": 3, "gain_db": -12}]
        with workdir_with(plan([segment("cut", 0, 4, "mute")], [tone_track(0, 4, gain_db=0, gain_points=points)])) as workdir:
            render_full_cli(workdir)
            samples = pcm_floats(workdir / "full.mp4")

        for center, expected in ((0.5, 0.0), (2.0, -6.0), (3.5, -12.0)):
            self.assert_level(samples, center - 0.05, center + 0.05, expected, f"instante {center}")

    def test_a7_normalizacao_mede_o_mix_com_as_trilhas(self) -> None:
        """A7: com `normalize_loudness` e trilhas, a LUFS integrada do MP4 fica a até 1 LU do alvo."""

        processing = {"normalize_loudness": True, "target_lufs": -20, "limiter": {"enabled": True, "ceiling_dbfs": -1}, "ducking": False}
        with workdir_with(plan([segment("cut", 0, 6, "mute")], [tone_track(0, 6, gain_db=-12)], processing)) as workdir:
            payload = render_full_cli(workdir)
            measured = ebur128_metrics(workdir / "full.mp4")

        self.assertAlmostEqual(measured["integrated_lufs"], -20.0, delta=1.0)
        self.assertTrue(payload["data"]["audio"]["loudness"]["within_tolerance"])

    def test_a8_limiter_com_trilhas_somadas_acima_do_teto_respeita_o_teto(self) -> None:
        """A8: duas trilhas de +12 dB somam bem acima de -6 dBFS e o pico real do MP4 fica no teto do limiter ou abaixo."""

        ceiling = -6.0
        processing = {"normalize_loudness": False, "target_lufs": -16, "limiter": {"enabled": True, "ceiling_dbfs": ceiling}, "ducking": False}
        tracks = [tone_track(0, 6, gain_db=12), tone_track(0, 6, gain_db=12, role="effect")]
        with workdir_with(plan([segment("cut", 0, 6, "mute")], tracks, processing)) as workdir:
            render_full_cli(workdir)
            peak = true_peak_dbfs(workdir / "full.mp4")
            # A pré-condição do critério: o mesmo mix sem o limiter passa do teto, então o limiter é quem o segura.
            (workdir / "plan.json").write_text(json.dumps(plan([segment("cut", 0, 6, "mute")], tracks)), encoding="utf-8")
            render_full_cli(workdir)
            unlimited_peak = true_peak_dbfs(workdir / "full.mp4")

        self.assertGreater(unlimited_peak, ceiling + 3, "sem o limiter o mix não passa do teto: o teste não exercita o limiter")
        self.assertLessEqual(peak, ceiling)

    def test_a6_pontos_de_ganho_usam_busca_binaria_e_o_ganho_segue_a_curva_de_cada_trecho(self) -> None:
        """A6 (custo): a expressão dos pontos tem profundidade logarítmica e uma rampa por caminho, e o ganho dela é o linear em dB dos pontos."""

        from editor.render.ffmpeg_graph import _gain_points_db_expression

        def depth(expression: str) -> int:
            """Maior aninhamento de `if(` na expressão."""

            stack: list[bool] = []
            deepest = 0
            for index, character in enumerate(expression):
                if character == "(":
                    stack.append(expression[max(0, index - 2):index] == "if")
                    deepest = max(deepest, sum(stack))
                elif character == ")":
                    stack.pop()
            return deepest

        def points(count: int) -> list[dict[str, float]]:
            return [{"t_s": round(10 * (index + 0.5) / (count + 0.5), 6), "gain_db": ((index * 7) % 13) - 6.0} for index in range(count)]

        self.assertEqual(_gain_points_db_expression([{"t_s": 1, "gain_db": -3}]), "-3")
        two = _gain_points_db_expression(points(2))
        self.assertEqual((depth(two), two.count("clip(")), (0, 1))
        sixty_four = _gain_points_db_expression(points(64))
        self.assertEqual(sixty_four.count("clip("), 63, "uma rampa por trecho")
        self.assertEqual(depth(sixty_four), 6, "63 trechos pedem seis comparações aninhadas, não 63 rampas somadas por amostra")
        # O ganho de cada amostra é o linear em dB dos pontos, constante antes do primeiro e depois do último.
        for count in (3, 5, 8):
            declared = points(count)
            expression = _gain_points_db_expression(declared)
            script = f"[0:a]aeval=val(ch)*pow(10\\,({expression})/20):c=same[o]"
            raw = run_ffmpeg(["-f", "lavfi", "-i", "aevalsrc=1:s=1000:d=10", "-filter_complex", script, "-map", "[o]", "-f", "f32le", "-"])
            samples = array("f")
            samples.frombytes(raw)
            self.assertEqual(len(samples), 10_000)
            for index in range(0, 10_000, 37):
                seconds = index / 1000
                if seconds <= declared[0]["t_s"]:
                    expected = declared[0]["gain_db"]
                elif seconds >= declared[-1]["t_s"]:
                    expected = declared[-1]["gain_db"]
                else:
                    after = next(position for position, item in enumerate(declared) if item["t_s"] > seconds)
                    before, following = declared[after - 1], declared[after]
                    fraction = (seconds - before["t_s"]) / (following["t_s"] - before["t_s"])
                    expected = before["gain_db"] + (following["gain_db"] - before["gain_db"]) * fraction
                self.assertAlmostEqual(20 * math.log10(samples[index]), expected, delta=1e-4, msg=f"{count} pontos em {seconds} s")

    def test_a11_fonte_usada_so_por_trilha_soa_e_com_janelas_e_igual_ao_render_sem_janelas(self) -> None:
        """A11: fonte de vídeo usada só por trilha (leitura de 12 s a 14 s de 30 s) sai igual com e sem janelas, na preview e na full."""

        gop_source = PROJECT_ROOT / f"tmp-audio-tracks-render-source-{uuid4().hex}.mp4"
        create_gop_source(gop_source)
        document = plan(
            [segment("cut", 0, 2, "mute")],
            [{"source_id": "gop", "role": "voice", "start_s": 0, "end_s": 2, "in_s": 12}],
        )
        document["sources"].append({"id": "gop", "kind": "video", "path": "sources/gop.mp4"})  # type: ignore[union-attr]
        try:
            with workdir_with(document) as workdir:
                shutil.copy2(gop_source, workdir / "sources" / "gop.mp4")
                windowed_graph = build_ffmpeg_graph(*load_validated_plan(workdir), canvas_width=160, canvas_height=90, windows=True)
                self.assertTrue(any(window is not None for window in windowed_graph.input_windows))

                with windows_disabled():
                    self.assertFalse(render_preview(workdir)["decode"]["windowed"])
                plain_preview = output_pcm(workdir / "preview.mp4")
                self.assertTrue(render_preview(workdir)["decode"]["windowed"])
                windowed_preview = output_pcm(workdir / "preview.mp4")
                approve_workflow(workdir)
                with windows_disabled():
                    self.assertFalse(render_full(workdir)["decode"]["windowed"])
                plain_full = output_pcm(workdir / "full.mp4")
                self.assertTrue(render_full(workdir)["decode"]["windowed"])
                windowed_full = output_pcm(workdir / "full.mp4")
        finally:
            gop_source.unlink(missing_ok=True)

        for name, plain, windowed in (("preview", plain_preview, windowed_preview), ("full", plain_full, windowed_full)):
            with self.subTest(name):
                self.assertGreater(max(abs(int.from_bytes(plain[index:index + 2], "little", signed=True)) for index in range(0, len(plain), 64)), 1000, "a trilha soa")
                self.assertEqual(windowed, plain)

    def test_a12_plano_sem_trilhas_nao_ganha_filtro_novo_e_o_com_trilhas_so_o_que_declara(self) -> None:
        """A12: sem `audio_tracks` o grafo não tem `acrossfade`, `sidechaincompress`, `aeval` nem `afade`; com trilhas só entra o que o plano declara."""

        base = plan([segment("cut", 0, 4, "mute")], [])
        del base["audio_tracks"]
        with workdir_with(base) as workdir:
            document, validation = load_validated_plan(workdir)
            without = build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90)
            review = build_review_audio_graph(document, validation, 0.0)
            (workdir / "plan.json").write_text(json.dumps(plan(base["segments"], [tone_track(0, 4)])), encoding="utf-8")  # type: ignore[arg-type]
            plain_document, plain_validation = load_validated_plan(workdir)
            plain = build_ffmpeg_graph(plain_document, plain_validation, canvas_width=160, canvas_height=90)
            (workdir / "plan.json").write_text(
                json.dumps(plan(base["segments"], [tone_track(0, 4, fade_in_s=1, gain_points=[{"t_s": 1, "gain_db": -3}])])),  # type: ignore[arg-type]
                encoding="utf-8",
            )
            shaped_document, shaped_validation = load_validated_plan(workdir)
            shaped = build_ffmpeg_graph(shaped_document, shaped_validation, canvas_width=160, canvas_height=90)

        self.assertFalse(without.has_audio)
        self.assertIsNone(review.audio_label)
        for token in ("acrossfade", "sidechaincompress", "aeval", "afade"):
            self.assertNotIn(token, without.filter_complex)
            self.assertNotIn(token, plain.filter_complex)
        self.assertTrue(plain.has_audio, "plano com todos os segmentos mute e trilhas tem áudio")
        self.assertNotIn("aeval", plain.filter_complex)
        self.assertNotIn("afade", plain.filter_complex)
        self.assertIn("volume=0dB", plain.filter_complex)
        self.assertIn("aeval=", shaped.filter_complex)
        self.assertIn("afade=t=in:st=0:d=1", shaped.filter_complex)
        self.assertNotIn("afade=t=out", shaped.filter_complex)
        for token in ("acrossfade", "sidechaincompress"):
            self.assertNotIn(token, shaped.filter_complex)

    def test_a7_a8_trilhas_entram_no_amix_global_antes_da_normalizacao_e_do_limiter(self) -> None:
        """A7, A8: as trilhas são somadas no `amix` global, e o ganho de normalização e o limiter vêm depois dele."""

        processing = {"normalize_loudness": True, "target_lufs": -16, "limiter": {"enabled": True, "ceiling_dbfs": -2}, "ducking": False}
        with workdir_with(plan([segment("cut", 0, 4, "mute")], [tone_track(0, 4), tone_track(1, 3)], processing)) as workdir:
            document, validation = load_validated_plan(workdir)
            graph = build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90, audio_gain_db=3.0)
            review = build_review_audio_graph(document, validation, 0.0, audio_gain_db=3.0)

        for filter_complex in (graph.filter_complex, review.filter_complex):
            self.assertIn("[apost0][apost1]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[aglobalmix]", filter_complex)
            self.assertLess(filter_complex.index("amix"), filter_complex.index("volume=3dB[anormalized]"))
            self.assertLess(filter_complex.index("volume=3dB[anormalized]"), filter_complex.index("alimiter"))
        self.assertEqual(graph.input_source_ids, ("cut", "tone"))


if __name__ == "__main__":
    unittest.main()
