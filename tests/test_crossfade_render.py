"""Testes da full e da preview com `cuts[].crossfade` (phase 18, passo 3: A3, A4, A5, A6 e A8).

Fontes geradas pelo FFmpeg num trabalho temporário `tmp-crossfade-render-<uuid4>` por teste, removido por `remove_tree`;
nada do projeto é simulado. As duas fontes de vídeo trazem ruído branco de sementes diferentes (não correlacionado), que
é o caso em que a soma sem crossfade sobe 3 dB e o crossfade equal-power (`afade curve=qsin`) mantém o nível. A medição é
de fora, sobre o MP4 publicado: RMS por janela do PCM f32 decodificado (A4 a A6) e `ebur128` a 192 kHz (A8). A3 compara os
grafos de um plano com J, L e áudio, sem o campo, com os hashes gravados com o código da 2.9.0 (commit `7fadb93`) antes da
mudança, porque nenhum golden anterior cobre J e L com áudio.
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

from editor.plan.validation import load_validated_plan
from editor.render import live
from editor.render.ffmpeg_graph import build_ffmpeg_graph, build_review_audio_graph
from tests.support import remove_tree, require_tools, without_frame_grid, without_position_retiming
from tests.test_full_render import approve_workflow, run_module
from tests.test_loudness import ebur128_metrics

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_SOURCES = PROJECT_ROOT / "tests" / "fixtures" / "workflow" / "sources"
SAMPLE_RATE = 48_000
SOURCE_SECONDS = 6.0
TOLERANCE_DB = 1.0
CUT_SECONDS = 1.0
NO_PROCESSING = {"normalize_loudness": False, "target_lufs": -16, "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False}


def run_ffmpeg(arguments: list[str]) -> bytes:
    """Executa o FFmpeg local e devolve o `stdout`; falha com o `stderr` quando o código de saída não é zero."""

    result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *arguments], capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def create_noise_source(path: Path, seed: int) -> None:
    """Gera um MP4 H.264 160x90 a 25 quadros com ruído branco estéreo AAC de amplitude 0,3 e a semente dada."""

    run_ffmpeg(
        [
            "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=25:duration={SOURCE_SECONDS:g}",
            "-f", "lavfi", "-i", f"anoisesrc=r={SAMPLE_RATE}:a=0.3:c=white:seed={seed}:d={SOURCE_SECONDS:g}",
            "-t", f"{SOURCE_SECONDS:g}", "-ac", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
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


def cut_plan(cut_type: str, crossfade: bool | None, processing: dict[str, object] | None = None) -> dict[str, object]:
    """Plano de dois segmentos de 3 s (fontes `na` e `nb`) com um corte `cut_type` de `CUT_SECONDS` depois do primeiro.

    A janela de áudio estendida pelo corte (4 s) é coberta pela faixa de 6 s da fonte. `crossfade` `None` omite o campo.
    """

    cut: dict[str, object] = {"after_segment": 1, "type": cut_type, "duration_s": CUT_SECONDS}
    if crossfade is not None:
        cut["crossfade"] = crossfade

    def segment(source_id: str, out_s: float) -> dict[str, object]:
        return {
            "video": {"source_id": source_id, "in_s": 0, "out_s": 3, "fit": "preserve"},
            "audio": {"mode": "keep", "tracks": [{"source_id": source_id, "in_s": 0, "out_s": out_s, "gain_db": 0}]},
        }

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "na", "kind": "video", "path": "sources/na.mp4"},
            {"id": "nb", "kind": "video", "path": "sources/nb.mp4"},
        ],
        "segments": [segment("na", 4 if cut_type == "l" else 3), segment("nb", 4 if cut_type == "j" else 3)],
        "cuts": [cut],
        "layers": [],
        "audio_processing": processing or NO_PROCESSING,
    }


@contextmanager
def workdir_with(document: dict[str, object]) -> Iterator[Path]:
    """Trabalho temporário com as duas fontes de ruído e o plano dado; removido ao sair."""

    path = PROJECT_ROOT / f"tmp-crossfade-render-{uuid4().hex}"
    (path / "sources").mkdir(parents=True)
    try:
        create_noise_source(path / "sources" / "na.mp4", 1)
        create_noise_source(path / "sources" / "nb.mp4", 2)
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


def render_full(document: dict[str, object]) -> tuple[array, dict[str, object]]:
    """Aprova e renderiza a full pela CLI real; devolve o PCM do MP4 e o envelope de sucesso."""

    with workdir_with(document) as workdir:
        approve_workflow(workdir)
        result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
        if result.returncode != 0:
            raise AssertionError(f"full não publicada: {result.stderr}\n{result.stdout}")
        return pcm_floats(workdir / "full.mp4"), json.loads(result.stdout)


# Plano de A3: três segmentos de 1,4 s, J de 0,25 s depois do primeiro e L de 0,25 s depois do segundo, com áudio `keep` e
# `mix`. Hashes (16 primeiros hex do SHA-256) gravados com o código da 2.9.0 (`7fadb93`) por `golden.py` sobre este plano.
GOLDEN_2_9_0 = {
    "plan_sha256": "eb23a87baa15e3cf",
    "full": "46736fc0fe4543c7",
    "preview": "3b95543b08774705",
    "review_audio_0": "dc0b67c26a676653",
    "review_audio_1_6": "af214c5d1dbd0b05",
}
"""Sem a chave do áudio da revisão: `live.review_audio_key` inclui caminho e `mtime_ns` das fontes, que mudam a cada trabalho
temporário. Ela é função do grafo-semente (o `review_audio_0` acima, igual ao da 2.9.0), das identidades das fontes, dos
argumentos do encoder e de `REVIEW_AUDIO_KEY_VERSION`, e o teste confere que o campo `crossfade: false` não a muda."""


def golden_plan() -> dict[str, object]:
    """Plano do A3, com a forma exata em que o golden da 2.9.0 foi gravado."""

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
        "cuts": [{"after_segment": 1, "type": "j", "duration_s": 0.25}, {"after_segment": 2, "type": "l", "duration_s": 0.25}],
        "layers": [],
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

    path = Path(tempfile.mkdtemp(prefix=f"tmp-crossfade-golden-{uuid4().hex[:8]}-", dir=PROJECT_ROOT))
    try:
        shutil.copytree(WORKFLOW_SOURCES, path / "sources", dirs_exist_ok=True)
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


class CrossfadeRenderTests(unittest.TestCase):
    """A full real e a preview com crossfade, medidas de fora, e a igualdade com a 2.9.0 sem o campo."""

    reference_db: float

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe e fixa o nível de uma fonte isolada (RMS de `na` em [0,5 s; 2,5 s])."""

        require_tools("ffmpeg", "ffprobe")
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT, prefix="tmp-crossfade-ref-") as folder:
            create_noise_source(Path(folder) / "na.mp4", 1)
            cls.reference_db = rms_db(pcm_floats(Path(folder) / "na.mp4"), 0.5, 2.5)

    def test_a3_plano_sem_crossfade_tem_hashes_e_grafos_da_2_9_0(self) -> None:
        """A3: sem `crossfade` (ou com `false`) o plano, a full, a preview, a revisão e a chave do áudio são os da 2.9.0."""

        document = golden_plan()
        with golden_workdir(document) as workdir:
            loaded, validation = load_validated_plan(workdir)
            full = build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True)
            measured = {
                "plan_sha256": validation["plan_sha256"][:16],
                "full": graph_digest(full),
                "preview": graph_digest(build_ffmpeg_graph(loaded, validation, canvas_width=640, canvas_height=360, windows=True)),
                "review_audio_0": graph_digest(build_review_audio_graph(loaded, validation, 0.0)),
                "review_audio_1_6": graph_digest(build_review_audio_graph(loaded, validation, 1.6)),
            }
            key_absent = live.review_audio_key(workdir, loaded, validation)
            for token in ("qsin", "acrossfade"):
                self.assertNotIn(token, full.filter_complex)
            # `crossfade: false` explícito muda o documento (e o hash do plano), não o áudio nem os grafos.
            explicit = golden_plan()
            for cut in explicit["cuts"]:  # type: ignore[union-attr]
                cut["crossfade"] = False
            (workdir / "plan.json").write_text(json.dumps(explicit), encoding="utf-8")
            loaded_false, validation_false = load_validated_plan(workdir)
            graph_false = build_ffmpeg_graph(loaded_false, validation_false, canvas_width=1280, canvas_height=720, windows=True)
            key_false = live.review_audio_key(workdir, loaded_false, validation_false)
            crossed = golden_plan()
            for cut in crossed["cuts"]:  # type: ignore[union-attr]
                cut["crossfade"] = True
            (workdir / "plan.json").write_text(json.dumps(crossed), encoding="utf-8")
            loaded_true, validation_true = load_validated_plan(workdir)
            key_true = live.review_audio_key(workdir, loaded_true, validation_true)
        self.assertEqual(measured, GOLDEN_2_9_0)
        self.assertEqual(key_false, key_absent)
        self.assertNotEqual(key_true, key_absent)
        self.assertEqual(graph_digest(graph_false), GOLDEN_2_9_0["full"])

    def test_a3_crossfade_true_muda_o_grafo_com_qsin_e_sem_acrossfade(self) -> None:
        """A3 (contraprova): com `crossfade: true` o grafo ganha `afade ... curve=qsin` nos dois lados e nunca `acrossfade`."""

        document = golden_plan()
        for cut in document["cuts"]:  # type: ignore[union-attr]
            cut["crossfade"] = True
        with golden_workdir(document) as workdir:
            loaded, validation = load_validated_plan(workdir)
            graph = build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True)
        self.assertNotEqual(graph_digest(graph), GOLDEN_2_9_0["full"])
        self.assertNotIn("acrossfade", graph.filter_complex)
        self.assertEqual(graph.filter_complex.count("curve=qsin"), 4)
        # As quatro cadeias exatas (cortes de 0,25 s): o `st` do fade-out é o relógio do grupo menos a duração do corte, e o
        # grupo do meio (J antes, L depois) leva o fade-in e o fade-out na mesma cadeia.
        for chain in (
            "afade=t=out:st=1.15:d=0.25:curve=qsin[aseg0]",
            "afade=t=in:st=0:d=0.25:curve=qsin,afade=t=out:st=1.65:d=0.25:curve=qsin[aseg1]",
            "afade=t=in:st=0:d=0.25:curve=qsin[aseg2]",
        ):
            self.assertIn(chain, graph.filter_complex)

    def assert_overlap_levels(self, cut_type: str, overlap: tuple[float, float]) -> None:
        """Mede o corte `cut_type` com e sem crossfade: A4/A5 (sobreposição) e A6 (fora dela)."""

        with_crossfade, _ = render_full(cut_plan(cut_type, True))
        without, _ = render_full(cut_plan(cut_type, None))
        start, end = overlap
        self.assertAlmostEqual(
            rms_db(with_crossfade, start, end), self.reference_db, delta=TOLERANCE_DB,
            msg=f"{cut_type} com crossfade: {rms_db(with_crossfade, start, end):.2f} dBFS",
        )
        self.assertGreater(
            rms_db(without, start, end), self.reference_db + TOLERANCE_DB,
            msg=f"{cut_type} sem crossfade: {rms_db(without, start, end):.2f} dBFS",
        )
        # A6: fora da sobreposição, cada lado soa em nível cheio, dentro de 1 dB do render sem crossfade.
        for outside in ((0.2, start - 0.2), (end + 0.2, 5.8)):
            self.assertAlmostEqual(
                rms_db(with_crossfade, *outside), rms_db(without, *outside), delta=TOLERANCE_DB,
                msg=f"{cut_type} fora da sobreposição {outside}",
            )

    def test_a4_corte_j_com_crossfade_mantem_o_nivel_na_sobreposicao(self) -> None:
        """A4, A6: num corte J de 1 s o RMS na sobreposição fica a 1 dB de uma fonte isolada, e sem crossfade passa de 1 dB acima."""

        self.assert_overlap_levels("j", (2.0, 3.0))

    def test_a5_corte_l_com_crossfade_mantem_o_nivel_na_sobreposicao(self) -> None:
        """A5, A6: o mesmo num corte L, com a sobreposição depois do fim do segmento que sai."""

        self.assert_overlap_levels("l", (3.0, 4.0))

    def test_a4_preview_tem_o_mesmo_crossfade_da_full(self) -> None:
        """A4: a preview do corte J com crossfade também mantém o nível na sobreposição (mesmo grafo de áudio da full)."""

        with workdir_with(cut_plan("j", True)) as workdir:
            result = run_module("render", "preview", "--workdir", str(workdir.resolve()), "--json")
            if result.returncode != 0:
                raise AssertionError(f"preview não publicada: {result.stderr}\n{result.stdout}")
            samples = pcm_floats(workdir / "preview.mp4")
        self.assertAlmostEqual(rms_db(samples, 2.0, 3.0), self.reference_db, delta=TOLERANCE_DB)

    def test_a8_normalizacao_com_crossfade_fica_a_1_lu_do_alvo(self) -> None:
        """A8: com normalização ligada e crossfade, a LUFS integrada do MP4 da full fica a até 1 LU do alvo."""

        processing = {"normalize_loudness": True, "target_lufs": -16, "limiter": {"enabled": True, "ceiling_dbfs": -1}, "ducking": False}
        with workdir_with(cut_plan("j", True, processing)) as workdir:
            approve_workflow(workdir)
            result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            if result.returncode != 0:
                raise AssertionError(f"full não publicada: {result.stderr}\n{result.stdout}")
            measured = ebur128_metrics(workdir / "full.mp4")
        self.assertAlmostEqual(measured["integrated_lufs"], -16.0, delta=1.0)


if __name__ == "__main__":
    unittest.main()
