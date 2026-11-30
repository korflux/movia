"""Verificação da decisão 5 da phase 18: o crossfade equal-power desde T é idêntico à full, amostra a amostra.

Responsabilidade: provar, num grafo FFmpeg real e sem módulo do produto, que dois grupos de áudio sobrepostos, cada um
com `afade curve=qsin` (fade-out no que sai, fade-in no que entra) e somados por `amix normalize=0`, saem idênticos
quando o render começa em T no MEIO da sobreposição, com o mesmo relógio adiantado da phase 17 (`asetpts=PTS+round(T/TB)`
antes do `afade` e `asetpts=PTS-STARTPTS` depois; ver `tests/test_audio_tracks_probe.py`). Os passos 3 e 4 da phase usam
a forma que este arquivo prova.

Modelo: o grupo A (seno de 440 Hz) toca de 0 a 6 s com fade-out nos últimos 2 s; o grupo B (seno de 660 Hz, frequência
diferente para não correlacionar) começa em 4 s, toca 6 s, com fade-in nos primeiros 2 s. A sobreposição é [4, 6]. Cada
grupo é cortado em `max(0, T - início)` (o `skip_s` do grafo), recebe o fade pelo relógio do grupo inteiro e é atrasado em
`max(0, início - T)` (o `adelay` do grafo).

Sem `acrossfade`: ele consome as duas entradas num filtro só, o que a decisão 3 da phase proíbe (o grupo de cada
segmento fica independente antes do `amix` global, onde normalização e limiter já valem).

Verificação, sem vermelho prévio: não muda código do produto, só mede o FFmpeg.
"""

from __future__ import annotations

import subprocess
import unittest

from editor import dependencies
from tests.support import require_tools

SAMPLE_RATE = 48000
BYTES_PER_FRAME = 8  # f32le estéreo
GROUP_SECONDS = 6.0
FADE_SECONDS = 2.0
B_START_S = 4.0
"""Início do grupo B na timeline; a sobreposição com A é [4, 6]."""

# T em segundos: 5,0 está no meio da sobreposição; 4,0 e 6,0 são as bordas; 5,1234567 está no meio do crossfade e fora
# da grade de amostras; 3,0 cai antes do crossfade (B ainda atrasado). Um T fora da grade ANTES de B ficaria de fora de
# propósito: o `adelay` em ms arredonda a amostra do atraso e muda o comprimento do trecho por 1 amostra, sem relação com
# o fade (é o arredondamento do atraso, não do crossfade).
SHIFTS = (5.0, 4.0, 6.0, 5.1234567, 3.0)


def group_chain(frequency: int, start_s: float, shift_s: float, fade: str) -> str:
    """Cadeia de um grupo: seno, corte desde T, relógio adiantado, `afade qsin`, relógio zerado e atraso na timeline."""

    skip_s = max(0.0, shift_s - start_s)
    delay_ms = max(0.0, start_s - shift_s) * 1000
    filters = [
        f"atrim=start={skip_s}:end={GROUP_SECONDS}",
        "asetpts=PTS-STARTPTS",
    ]
    if skip_s > 0:
        filters.append(f"asetpts=PTS+round({skip_s}/TB)")
    if fade == "out":
        filters.append(f"afade=t=out:st={GROUP_SECONDS - FADE_SECONDS}:d={FADE_SECONDS}:curve=qsin")
    else:
        filters.append(f"afade=t=in:st=0:d={FADE_SECONDS}:curve=qsin")
    if skip_s > 0:
        filters.append("asetpts=PTS-STARTPTS")
    filters.extend(["aresample=48000:async=0", "aformat=sample_rates=48000:channel_layouts=stereo"])
    if delay_ms > 0:
        filters.append(f"adelay={delay_ms}|{delay_ms}")
    return f"sine=f={frequency}:r={SAMPLE_RATE}:d={GROUP_SECONDS + 1},aformat=sample_fmts=fltp," + ",".join(filters)


def render_mix(shift_s: float, fades: bool = True) -> bytes:
    """Renderiza o `amix normalize=0` dos grupos A e B desde `shift_s` em PCM f32 estéreo e devolve os bytes."""

    executable = dependencies.resolve_executable("ffmpeg")
    a = group_chain(440, 0.0, shift_s, "out")
    b = group_chain(660, B_START_S, shift_s, "in")
    if not fades:
        a = a.replace(f"afade=t=out:st={GROUP_SECONDS - FADE_SECONDS}:d={FADE_SECONDS}:curve=qsin", "anull")
        b = b.replace(f"afade=t=in:st=0:d={FADE_SECONDS}:curve=qsin", "anull")
    graph = f"{a}[ga];{b}[gb];[ga][gb]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[out]"
    result = subprocess.run(
        [str(executable), "-hide_banner", "-loglevel", "error", "-filter_complex", graph, "-map", "[out]", "-f", "f32le", "-"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


class CrossfadeShiftProbeTest(unittest.TestCase):
    """Compara o mix desde T com o trecho [T, fim] do mix desde 0."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg")

    def test_crossfade_qsin_desde_t_e_identico_ao_trecho_da_full(self) -> None:
        full = render_mix(0.0)
        for shift_s in SHIFTS:
            with self.subTest(shift_s=shift_s):
                shifted = render_mix(shift_s)
                tail = full[int(round(shift_s * SAMPLE_RATE)) * BYTES_PER_FRAME :]
                self.assertEqual(len(shifted), len(tail))
                self.assertEqual(shifted, tail)

    def test_o_fade_muda_a_sobreposicao(self) -> None:
        """Guarda o próprio teste: sem os fades o mix na sobreposição é outro, então a igualdade acima não é trivial."""

        with_fades = render_mix(5.0)
        without = render_mix(5.0, fades=False)
        self.assertEqual(len(with_fades), len(without))
        self.assertNotEqual(with_fades, without)


if __name__ == "__main__":
    unittest.main()
