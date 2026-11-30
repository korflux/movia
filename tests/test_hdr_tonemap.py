"""Tone mapping de HDR (2.17.0): fonte PQ ou HLG usada sem `input_lut` sai em SDR BT.709 pelo `zscale` e `tonemap`.

Cobre:

1. Validação: `profile.hdr_tonemap` booleano (padrão verdadeiro), `tonemap` no registro só das fontes HDR, fonte HDR com
   `input_lut` sem tone mapping e com o aviso, e o tone mapping ativando cor (aprovação v3 e marca BT.709).
2. Grafo: a cadeia de `_tonemap_filters` entra no ramo do segmento e na camada de vídeo HDR, com os valores de cor da
   allowlist; desligada ou sem HDR, nada de `zscale`.
3. Render real: a full com tone mapping difere da conversão direta, sai marcada BT.709, e o stream ao vivo e a janela da
   revisão a partir de T são, quadro a quadro, a full.

Fontes HEVC Main 10 marcadas como PQ e HLG geradas aqui por `ffmpeg -f lavfi` + `libx265`, em `tmp-hdr-<uuid4>`.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from uuid import uuid4

from editor.contracts import CliError
from editor.integrity.approval import approve_workdir
from editor.plan.validation import load_validated_plan, validate_plan
from editor.render import live
from editor.render.ffmpeg_graph import TONEMAP_INPUT_DEFAULTS, _tonemap_input, build_ffmpeg_graph
from editor.render.full import render_full
from tests.support import remove_tree, require_tools
from tests.test_finish_review import window_digests
from tests.test_live_stream import full_outputs, live_outputs

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NO_PROCESSING = {"normalize_loudness": False, "target_lufs": -16, "limiter": {"enabled": False, "ceiling_dbfs": -1},
                 "ducking": False}
IDENTITY_CUBE = "LUT_3D_SIZE 2\n" + "".join(f"{r} {g} {b}\n" for b in (0, 1) for g in (0, 1) for r in (0, 1))


def make_hdr(path: Path, transfer: str) -> None:
    """HEVC Main 10 de 2 s, 320x180 a 25 quadros, marcado BT.2020 com a transferência dada (`smpte2084` ou HLG)."""

    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=320x180:rate=25:duration=2", "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
         "-x265-params", f"log-level=error:keyint=25:colorprim=bt2020:transfer={transfer}:colormatrix=bt2020nc",
         "-color_primaries", "bt2020", "-color_trc", transfer, "-colorspace", "bt2020nc", str(path)],
        check=True, capture_output=True,
    )


def plan(profile: dict | None = None, sources: list[dict] | None = None, layers: list[dict] | None = None) -> dict:
    """Plano 16:9 de dois segmentos de 1 s da fonte `pq`, sem áudio."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9", **(profile or {})},
        "sources": sources or [{"id": "pq", "kind": "video", "path": "sources/pq.mp4"}],
        "segments": [
            {"video": {"source_id": "pq", "in_s": 0, "out_s": 1, "fit": "preserve"}, "audio": {"mode": "mute", "tracks": []}},
            {"video": {"source_id": "pq", "in_s": 1, "out_s": 2, "fit": "preserve"}, "audio": {"mode": "mute", "tracks": []}},
        ],
        "cuts": [],
        "layers": layers or [],
        "audio_processing": NO_PROCESSING,
    }


def psnr(first: Path, second: Path) -> float:
    """PSNR médio entre os vídeos de dois MP4 do mesmo tamanho (filtro `psnr` do FFmpeg)."""

    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(first), "-i", str(second), "-lavfi", "psnr", "-f", "null", "-"],
        capture_output=True, encoding="utf-8", errors="replace", check=True,
    )
    line = next(item for item in result.stderr.splitlines() if "PSNR" in item and "average:" in item)
    return float(line.split("average:")[1].split()[0])


class HdrTonemapTests(unittest.TestCase):
    """Validação, grafo e render real do tone mapping."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.cache = PROJECT_ROOT / f"tmp-hdr-source-{uuid4().hex}"
        cls.cache.mkdir()
        make_hdr(cls.cache / "pq.mp4", "smpte2084")
        make_hdr(cls.cache / "hlg.mp4", "arib-std-b67")

    @classmethod
    def tearDownClass(cls) -> None:
        remove_tree(cls.cache)

    def workdir(self, document: dict) -> Path:
        root = PROJECT_ROOT / f"tmp-hdr-{uuid4().hex}"
        (root / "sources").mkdir(parents=True)
        (root / ".tmp").mkdir()
        for name in ("pq.mp4", "hlg.mp4"):
            (root / "sources" / name).write_bytes((self.cache / name).read_bytes())
        (root / "sources" / "id.cube").write_text(IDENTITY_CUBE, encoding="utf-8")
        (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        self.addCleanup(remove_tree, root)
        return root

    def test_validation_marks_tonemap_activates_color_and_spares_the_input_lut(self) -> None:
        root = self.workdir(plan())
        document, validation = load_validated_plan(root)
        self.assertEqual(validation["sources"][0]["tonemap"], True)
        self.assertTrue(validation["_color_active"])
        self.assertNotIn("warnings", validate_plan(root))
        # Cor ativa: a aprovação passa a ser a v3 (com a lista de LUTs, aqui vazia).
        approve_workdir(root)
        self.assertEqual(json.loads((root / "approval.json").read_text(encoding="utf-8"))["schema_version"], 3)

        off = self.workdir(plan({"hdr_tonemap": False}))
        result = validate_plan(off)
        self.assertEqual(result["sources"][0]["tonemap"], False)
        self.assertEqual(result["warnings"], [{"code": "HDR_NOT_TONEMAPPED", "items": ["pq"]}])

        with_lut = self.workdir(plan(sources=[{"id": "pq", "kind": "video", "path": "sources/pq.mp4",
                                               "input_lut": "sources/id.cube"}]))
        result = validate_plan(with_lut)
        self.assertEqual(result["sources"][0]["tonemap"], False)
        self.assertEqual(result["warnings"], [{"code": "HDR_NOT_TONEMAPPED", "items": ["pq"]}])

        bad = self.workdir(plan({"hdr_tonemap": "sim"}))
        with self.assertRaises(CliError) as refused:
            validate_plan(bad)
        self.assertIn("hdr_tonemap", refused.exception.message)

    def test_graph_has_the_tonemap_chain_in_segments_and_video_layers_only_when_on(self) -> None:
        layer = {"type": "video", "source_id": "hlg", "start_s": 0, "end_s": 1, "x": 0.6, "y": 0.6, "width": 0.3,
                 "height": 0.3, "fit": "contain", "in_s": 0, "out_s": 1}
        sources = [{"id": "pq", "kind": "video", "path": "sources/pq.mp4"},
                   {"id": "hlg", "kind": "video", "path": "sources/hlg.mp4"}]
        root = self.workdir(plan(sources=sources, layers=[layer]))
        document, validation = load_validated_plan(root)
        graph = build_ffmpeg_graph(document, validation, canvas_width=320, canvas_height=180).filter_complex
        self.assertEqual(graph.count("zscale=tin=smpte2084:pin=bt2020:min=bt2020nc:rin=tv:t=linear:npl=100"), 2)
        self.assertEqual(graph.count("zscale=tin=arib-std-b67:pin=bt2020:min=bt2020nc:rin=tv:t=linear:npl=100"), 1)
        self.assertEqual(graph.count("tonemap=tonemap=hable:desat=0"), 3)
        self.assertIn("setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709", graph)
        off = self.workdir(plan({"hdr_tonemap": False}, sources=sources, layers=[layer]))
        document, validation = load_validated_plan(off)
        self.assertNotIn("zscale", build_ffmpeg_graph(document, validation, canvas_width=320, canvas_height=180).filter_complex)
        # Valor fora da allowlist nunca chega ao grafo cru.
        self.assertEqual(_tonemap_input({"color_transfer": "x:y", "color_primaries": None, "color_space": "evil"})[:3],
                         TONEMAP_INPUT_DEFAULTS)

    def test_full_is_tonemapped_marked_bt709_and_the_review_equals_the_full(self) -> None:
        on = self.workdir(plan())
        approve_workdir(on)
        render_full(on, accel="none")
        off = self.workdir(plan({"hdr_tonemap": False}))
        approve_workdir(off)
        render_full(off, accel="none")
        marking = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=color_transfer,color_primaries",
             "-of", "csv=p=0", str(on / "full.mp4")], capture_output=True, encoding="utf-8", check=True,
        ).stdout.strip()
        self.assertEqual(marking, "bt709,bt709")
        # O PQ lido como PQ e levado a SDR muda a imagem; a conversão direta só reinterpreta os códigos. Medido no
        # FFmpeg 9.0.1: cerca de 25 dB entre as duas, contra mais de 40 dB de duas codificações da mesma imagem.
        self.assertLess(psnr(on / "full.mp4", off / "full.mp4"), 30.0)

        document, validation = load_validated_plan(on)
        reference = full_outputs(on, document, validation)
        self.assertEqual(len(reference.frames), 50)
        for start in (0.0, 0.52, 1.0):
            with self.subTest(t=start):
                state, produced = live_outputs(on, document, validation, start)
                first = round(start * state.frame_rate)
                self.assertEqual([digest for _, _, digest in produced.frames],
                                 [digest for _, _, digest in reference.frames[first:]])
        state = live.prepare_review_video(on, document, validation, 10, 30, "full")
        self.assertEqual(window_digests(on, state), [digest for _, _, digest in reference.frames[10:40]])


if __name__ == "__main__":
    unittest.main()
