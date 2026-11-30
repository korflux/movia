"""Phase 21, passo 6c: o proxy de uma fonte em faixa cheia (`yuvj420p`) é aceito pela verificação e lido pela regra do grafo.

O proxy de CPU e o de GPU mantêm a faixa da fonte: um H.264 `yuvj420p` vira proxy `yuvj420p` de faixa `pc`. A verificação
do proxy (`_verify_proxy`) exigia `yuv420p` e o recusava (`STREAM_MISMATCH`), então a fonte ficava sem proxy. Agora ela aceita
`yuvj420p` só quando o original também é `yuvj420p` (o proxy herda a faixa da fonte; fonte `yuv420p` com proxy `yuvj420p`
continua recusada). A conversão para a faixa de TV acontece na leitura, pelo mesmo `scale=in_range=pc:out_range=tv` do grafo
da revisão, da preview e da full, porque o registro de faixa é da fonte e o proxy herda.

Cobre: o `proxy build` real aceita a fonte e publica; o proxy de GPU (só com GPU) passa pela mesma verificação; a revisão em
fração que lê o proxy mostra Y perto de 16 e 235; a recusa de `yuv420p` com proxy `yuvj420p` não mudou.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest
from uuid import uuid4

from editor import dependencies
from editor.plan.validation import load_validated_plan
from editor.render import live
from editor.render.proxy import (
    _ProxyFailure, _VideoStream, _ffmpeg_arguments, _probe_video_stream, _verify_proxy, build_proxies,
)
from tests.support import remove_tree, require_tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GPU_PRESENT = bool(shutil.which("nvidia-smi") and dependencies.gpu_acceleration_available())
WIDE, TALL = 1_920, 1_080


def make_full_range_source(path: Path) -> None:
    """H.264 `yuvj420p` 1920x1080 de 1 s: Y 0 na metade esquerda e Y 255 na direita, croma neutro (precisa de proxy)."""

    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"color=c=gray:s={WIDE}x{TALL}:r=25:d=1,format=yuvj420p,"
         f"geq=lum='if(lt(X,W/2),0,255)':cb=128:cr=128,setparams=range=pc",
         "-c:v", "libx264", "-pix_fmt", "yuvj420p", "-an", str(path)],
        check=True, capture_output=True,
    )


class FullRangeProxyTests(unittest.TestCase):
    """Proxy de fonte em faixa cheia: verificação e leitura."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.base = PROJECT_ROOT / f"tmp-fullrange-proxy-{uuid4().hex}"
        cls.base.mkdir()
        cls.addClassCleanup(remove_tree, cls.base)
        cls.source = cls.base / "cheia.mp4"
        make_full_range_source(cls.source)

    def workdir(self) -> Path:
        root = self.base / f"trabalho-{uuid4().hex}"
        (root / "sources").mkdir(parents=True)
        shutil.copy2(self.source, root / "sources" / "cheia.mp4")
        plan = {
            "schema_version": 2, "profile": {"aspect_ratio": "16:9"},
            "sources": [{"id": "cheia", "kind": "video", "path": "sources/cheia.mp4"}],
            "segments": [{"video": {"source_id": "cheia", "in_s": 0, "out_s": 0.8, "fit": "preserve"},
                          "audio": {"mode": "mute", "tracks": []}}],
            "cuts": [], "layers": [],
            "audio_processing": {"normalize_loudness": False, "target_lufs": -16,
                                 "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False},
        }
        (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        return root

    def test_proxy_build_accepts_and_publishes_the_proxy_of_a_full_range_source(self) -> None:
        """O `proxy build` real cria o proxy da fonte `yuvj420p` (antes: `failed` com `STREAM_MISMATCH`)."""

        root = self.workdir()
        entry = build_proxies(root)["proxies"][0]
        self.assertEqual((entry["source_id"], entry["status"]), ("cheia", "created"), entry)
        self.assertTrue((root / "proxy" / "cheia.mp4").is_file())

    def verified_proxy(self, gpu: bool) -> None:
        """Gera o proxy pelos argumentos reais (`gpu` escolhe NVDEC e NVENC) e o passa por `_verify_proxy`."""

        original = _probe_video_stream(self.source, 1.0)
        self.assertEqual(original.pix_fmt, "yuvj420p")
        proxy = self.base / f"proxy{int(gpu)}.mp4"
        subprocess.run(["ffmpeg", *_ffmpeg_arguments(self.source, proxy, gpu=gpu)], check=True, capture_output=True)
        measured = _probe_video_stream(proxy, 1.0)
        self.assertEqual(measured.pix_fmt, "yuvj420p")
        _verify_proxy(original, measured)

    def test_cpu_proxy_keeps_the_range_and_passes_the_verification(self) -> None:
        self.verified_proxy(gpu=False)

    @unittest.skipUnless(GPU_PRESENT, "GPU ausente: nvidia-smi ou FFmpeg sem NVENC e CUDA")
    def test_gpu_proxy_keeps_the_range_and_passes_the_verification(self) -> None:
        self.verified_proxy(gpu=True)

    def test_a_yuvj_proxy_of_a_limited_range_source_is_still_refused(self) -> None:
        """O proxy herda a faixa da fonte: proxy `yuvj420p` de original `yuv420p`, ou de outro formato, continua recusado."""

        base = dict(packets=25, start_time=0.0, duration=1.0, frame_rate=25.0, codec="h264", width=1280, height=720)
        tv_original = _VideoStream(pix_fmt="yuv420p", **base)
        with self.assertRaises(_ProxyFailure):
            _verify_proxy(tv_original, _VideoStream(pix_fmt="yuvj420p", **base))
        with self.assertRaises(_ProxyFailure):
            _verify_proxy(_VideoStream(pix_fmt="yuvj420p", **base), _VideoStream(pix_fmt="yuv444p", **base))
        _verify_proxy(tv_original, _VideoStream(pix_fmt="yuv420p", **base))

    def test_review_fraction_reading_the_proxy_converts_the_range(self) -> None:
        """A revisão em fração que lê o proxy da fonte em faixa cheia mostra Y perto de 16 e 235."""

        root = self.workdir()
        build_proxies(root)
        document, validation = load_validated_plan(root)
        proxy = root / "proxy" / "cheia.mp4"
        state = live.prepare_review_video(root, document, validation, 5, 1, "1/2", read_paths={"cheia": proxy})
        self.assertEqual(state.proxy_sources, ("cheia",))
        script = root / "review-filter.txt"
        script.write_text(state.graph.filter_complex, encoding="utf-8")
        output = ["-map", f"[{state.graph.video_label}]", "-frames:v", "1", "-an", "-f", "rawvideo", "-pix_fmt", "yuv420p",
                  "pipe:1"]
        raw = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", *live.live_arguments(state, script, output)],
            capture_output=True, check=True,
        ).stdout
        width, height = state.width, state.height
        row = (height // 2) * width
        self.assertLessEqual(abs(raw[row + width // 4] - 16), 2)
        self.assertLessEqual(abs(raw[row + 3 * width // 4] - 235), 2)


if __name__ == "__main__":
    unittest.main()
