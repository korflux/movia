"""Verificação da decisão 7 e da escala da phase 19: a curva de ducking por `aeval` é idêntica desde T e cabe num episódio.

Responsabilidade: provar, num grafo FFmpeg real, duas premissas do ducking antes de o produto o implementar.
1. Desde T (relógio da trilha adiantado por `asetpts=PTS+round(T/TB)`, o `_clock_shift` que a revisão já usa) a curva de
   ducking por `aeval` dá o mesmo PCM que o trecho [T, fim] do render desde 0, inclusive com T no meio de uma descida e de
   uma subida e fora da grade de amostras. É a decisão 2 (curva por relógio, sem `sidechaincompress`, que tem estado).
2. Uma curva de episódio (2.000 trechos de fala em 26 min, 8.000 pontos) passa pelo parser do FFmpeg e roda mais rápido que
   o tempo real, com a árvore de busca de `_gain_points_db_expression` (o padrão das trilhas da phase 17).

A curva do teste é a do ducking com trapézio por fala: 0 dB em `s`, `reduction_db` em `s + attack`, mantido até `e` e de
volta a 0 dB em `e + release`. O grafo vai por arquivo de script (`dependencies.ffmpeg_filter_option`) porque a expressão de 8.000 pontos passa de
centenas de KiB, acima do limite da linha de comando do Windows (o produto também entrega o grafo por arquivo).

Verificação, sem vermelho prévio: não muda código do produto, só mede o FFmpeg.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from editor import dependencies
from editor.render.ffmpeg_graph import _clock_shift, _gain_points_db_expression
from tests.support import remove_tree, require_tools

SAMPLE_RATE = 48000
BYTES_PER_FRAME = 8  # f32le estéreo
TRACK_SECONDS = 8.0
REDUCTION_DB = -12.0

# Uma fala em [2,0 ; 4,0] com ataque de 1,0 s e release de 1,5 s: a descida vai de 2,0 a 3,0 s e a subida de 4,0 a 5,5 s.
SPEECH = ((2.0, 4.0),)
ATTACK_S = 1.0
RELEASE_S = 1.5

# T em segundos: 2,5 está no meio da descida, 4,6 no meio da subida e 2,3456789 não cai em amostra inteira.
SHIFTS = (2.5, 4.6, 2.3456789)

EPISODE_SECONDS = 26 * 60
EPISODE_SPEECH_COUNT = 2000


def ducking_points(speech: tuple[tuple[float, float], ...], attack_s: float, release_s: float) -> list[dict[str, float]]:
    """Pontos `{t_s, gain_db}` do ducking: trapézio por fala, quatro pontos por trecho, `t_s` estritamente crescente."""

    points: list[dict[str, float]] = []
    for start, end in speech:
        points.extend(
            [
                {"t_s": start, "gain_db": 0.0},
                {"t_s": start + attack_s, "gain_db": REDUCTION_DB},
                {"t_s": end, "gain_db": REDUCTION_DB},
                {"t_s": end + release_s, "gain_db": 0.0},
            ]
        )
    return points


def run_graph(workdir: Path, graph: str, duration_s: float, output: str) -> subprocess.CompletedProcess[bytes]:
    """Roda o grafo `graph` (arquivo de script) sobre um seno de 440 Hz de `duration_s` e devolve o processo.

    `output` é `pcm` (f32le no stdout) ou `null` (descarta; mede só o custo do grafo).
    """

    script = workdir / "graph.txt"
    script.write_text(graph, encoding="utf-8")
    executable = dependencies.resolve_executable("ffmpeg")
    output_arguments = ["-f", "f32le", "-"] if output == "pcm" else ["-f", "null", "-"]
    return subprocess.run(
        [
            str(executable), "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=f=440:r={SAMPLE_RATE}:d={duration_s}",
            dependencies.ffmpeg_filter_option(), str(script),
            "-map", "[out]", *output_arguments,
        ],
        capture_output=True,
        check=False,
    )


def track_graph(points: list[dict[str, float]], shift_s: float, ducked: bool = True) -> str:
    """Grafo da trilha: corta em T, adianta o relógio em T, aplica a curva por `aeval`, zera o relógio e padroniza o formato.

    O `aformat=channel_layouts=stereo` inicial leva o seno mono ao estéreo ANTES do `aeval`: no FFmpeg 9.0.1 um `aeval`
    sobre áudio mono seguido direto de `aformat` para estéreo encerra o processo com violação de acesso (medido nesta
    verificação). O grafo do produto não cai nisso porque o `aresample=48000:async=0` fica entre o `aeval` e o `aformat`
    final de `_audio_track_filter` (medido: com ele, mono e estéreo passam). Mesma forma de `_track_shaping_filters` (`asetpts=PTS+round(T/TB)` antes, `aeval` e `aformat=fltp`, `PTS-STARTPTS` depois).
    """

    filters = ["aformat=channel_layouts=stereo"]
    if shift_s > 0:
        filters.extend([f"atrim=start={shift_s}", "asetpts=PTS-STARTPTS"])
    if ducked:
        if shift_s > 0:
            filters.append(f"asetpts=PTS+{_clock_shift(shift_s)}")
        filters.append(f"aeval=val(ch)*pow(10\\,({_gain_points_db_expression(points)})/20):c=same")
        filters.append("aformat=sample_fmts=fltp")
        if shift_s > 0:
            filters.append("asetpts=PTS-STARTPTS")
    filters.append("aformat=sample_rates=48000:channel_layouts=stereo")
    return f"[0:a]{','.join(filters)}[out]"


class DuckingShiftProbeTest(unittest.TestCase):
    """Compara a curva de ducking desde T com o trecho [T, fim] da curva desde 0."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg")

    def setUp(self) -> None:
        self.workdir = Path(tempfile.mkdtemp(prefix="tmp-ducking-probe-", dir=Path.cwd()))
        self.addCleanup(remove_tree, self.workdir)

    def render(self, shift_s: float, ducked: bool = True) -> bytes:
        """PCM f32 estéreo da trilha de 8 s com ducking (ou sem) a partir de `shift_s`."""

        points = ducking_points(SPEECH, ATTACK_S, RELEASE_S)
        result = run_graph(self.workdir, track_graph(points, shift_s, ducked), TRACK_SECONDS, "pcm")
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout

    def test_curva_desde_t_no_meio_de_descida_e_subida_e_identica_ao_trecho_da_full(self) -> None:
        full = self.render(0.0)
        self.assertNotEqual(full, self.render(0.0, ducked=False), "a curva precisa alterar o sinal")
        for shift_s in SHIFTS:
            with self.subTest(shift_s=shift_s):
                shifted = self.render(shift_s)
                tail = full[int(round(shift_s * SAMPLE_RATE)) * BYTES_PER_FRAME:]
                self.assertEqual(len(shifted), len(tail))
                self.assertEqual(shifted, tail)


class DuckingEpisodeScaleProbeTest(unittest.TestCase):
    """Curva de episódio: 2.000 falas em 26 min passam pelo parser e rodam mais rápido que o tempo real."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg")

    def test_duas_mil_falas_em_26_minutos_passam_pelo_parser_e_rodam_mais_rapido_que_o_tempo_real(self) -> None:
        pitch = EPISODE_SECONDS / EPISODE_SPEECH_COUNT
        speech = tuple((index * pitch + 0.1, index * pitch + 0.4) for index in range(EPISODE_SPEECH_COUNT))
        points = ducking_points(speech, 0.05, 0.3)
        self.assertEqual(len(points), 4 * EPISODE_SPEECH_COUNT)
        workdir = Path(tempfile.mkdtemp(prefix="tmp-ducking-probe-", dir=Path.cwd()))
        self.addCleanup(remove_tree, workdir)
        started = time.monotonic()
        result = run_graph(workdir, track_graph(points, 0.0), EPISODE_SECONDS, "null")
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        print(f"\ncurva de {len(points)} pontos em {EPISODE_SECONDS} s: {elapsed:.1f} s de relógio")
        self.assertLess(elapsed, EPISODE_SECONDS, "o ducking precisa rodar mais rápido que o tempo real")


if __name__ == "__main__":
    unittest.main()
