"""Verificação da decisão 10 da phase 17: a revisão desde T da automação de uma trilha é idêntica à full, amostra a amostra.

Responsabilidade: provar, num grafo FFmpeg real e sem módulo do produto, QUAL forma de automação de ganho e de fade fica
idêntica quando o render começa em T com o relógio da trilha adiantado (`asetpts=PTS+round(T/TB)`, a mesma ideia do
`_clock_shift` do vídeo em `render/ffmpeg_graph.py`). Os passos 3 e 4 da phase usam a forma que este arquivo prova.

Achados que o arquivo fixa (guarda contra mudança de comportamento do FFmpeg):
- `afade` linear é por amostra e sai idêntico desde qualquer T, inclusive no meio do fade.
- `volume ... eval=frame` NÃO é idêntico desde um T fora da grade de quadros: a expressão é avaliada uma vez por quadro, e
  o quadro parcial que o `atrim` deixa em T muda onde cada quadro começa, logo muda o degrau de ganho entre dois pontos.
- `aeval` com a mesma expressão é avaliado por amostra e sai idêntico desde qualquer T.

Verificação, sem vermelho prévio: não muda código do produto, só mede o FFmpeg.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import unittest

from editor import dependencies
from tests.support import require_tools

TRACK_SECONDS = 6.0
FADE_SECONDS = 2.0
SAMPLE_RATE = 48000
BYTES_PER_FRAME = 8  # f32le estéreo
GAIN_POINTS = ((1.0, 0.0), (3.0, -12.0))
"""Pontos de ganho (t_s da trilha, dB): constantes fora deles, linear em dB entre eles."""

# T em segundos: 1,5 está no meio do fade-in e entre os dois pontos; 5,0 está no meio do fade-out e depois dos pontos;
# 1,2345678 não cai em amostra inteira e fica fora da grade de quadros de 1024 amostras.
SHIFTS = (1.5, 5.0, 1.2345678)


def gain_db_expression(clock: str) -> str:
    """Ganho em dB linear por trechos entre `GAIN_POINTS`, em função do relógio `clock` da trilha (soma de rampas com `clip`)."""

    expression = f"{GAIN_POINTS[0][1]}"
    for (start, start_db), (end, end_db) in zip(GAIN_POINTS, GAIN_POINTS[1:]):
        expression += f"+({end_db - start_db})*clip(({clock}-{start})/{end - start}\,0\,1)"
    return expression


def render_track(shift_s: float, automation: str) -> bytes:
    """Renderiza a trilha de seno de 440 Hz desde `shift_s` em PCM f32 estéreo e devolve os bytes.

    `automation` escolhe a forma do ganho: `volume_frame` (`volume` com `eval=frame`), `aeval` (por amostra) ou `none`
    (só o `afade`). Com `shift_s` maior que 0 corta a trilha em T e adianta o relógio em T, como a revisão faz com o vídeo.
    """

    executable = dependencies.resolve_executable("ffmpeg")
    filters = [f"atrim=start={shift_s}:end={TRACK_SECONDS}", "asetpts=PTS-STARTPTS"]
    if shift_s > 0:
        filters.append(f"asetpts=PTS+round({shift_s}/TB)")
    linear = f"pow(10\,({gain_db_expression('t')})/20)"
    if automation == "volume_frame":
        filters.append(f"volume='{linear}':eval=frame")
    elif automation == "aeval":
        filters.append(f"aeval=val(ch)*{linear}:c=same")
    filters.extend(
        [
            f"afade=t=in:st=0:d={FADE_SECONDS}",
            f"afade=t=out:st={TRACK_SECONDS - FADE_SECONDS}:d={FADE_SECONDS}",
        ]
    )
    if shift_s > 0:
        filters.append("asetpts=PTS-STARTPTS")
    filters.extend(["aresample=48000:async=0", "aformat=sample_rates=48000:channel_layouts=stereo"])
    result = subprocess.run(
        [
            str(executable), "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=f=440:r={SAMPLE_RATE}:d={TRACK_SECONDS + 1}",
            "-filter_complex", f"[0:a]{','.join(filters)}[out]",
            "-map", "[out]", "-f", "f32le", "-",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def differing_bytes(left: bytes, right: bytes) -> int:
    """Quantidade de bytes diferentes entre dois PCM do mesmo tamanho."""

    return sum(a != b for a, b in zip(left, right))


class AudioTrackShiftProbeTest(unittest.TestCase):
    """Compara o render desde T com o trecho [T, fim] do render desde 0, por forma de automação."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg")

    def tail_of_full(self, full: bytes, shift_s: float) -> bytes:
        """Trecho [T, fim] do PCM do render desde 0 (T arredondado à amostra, como o `atrim` faz)."""

        return full[int(round(shift_s * SAMPLE_RATE)) * BYTES_PER_FRAME:]

    def test_afade_desde_t_e_identico_ao_trecho_da_full(self) -> None:
        full = render_track(0.0, "none")
        for shift_s in SHIFTS:
            with self.subTest(shift_s=shift_s):
                shifted = render_track(shift_s, "none")
                self.assertEqual(len(shifted), len(self.tail_of_full(full, shift_s)))
                self.assertEqual(shifted, self.tail_of_full(full, shift_s))

    def test_aeval_com_afade_desde_t_e_identico_ao_trecho_da_full(self) -> None:
        full = render_track(0.0, "aeval")
        for shift_s in SHIFTS:
            with self.subTest(shift_s=shift_s):
                shifted = render_track(shift_s, "aeval")
                self.assertEqual(len(shifted), len(self.tail_of_full(full, shift_s)))
                self.assertEqual(shifted, self.tail_of_full(full, shift_s))

    def test_volume_eval_frame_desde_t_fora_da_grade_de_quadros_nao_e_identico(self) -> None:
        full = render_track(0.0, "volume_frame")
        shifted = render_track(1.5, "volume_frame")
        tail = self.tail_of_full(full, 1.5)
        self.assertEqual(len(shifted), len(tail))
        self.assertGreater(differing_bytes(shifted, tail), 0)


if __name__ == "__main__":
    unittest.main()
