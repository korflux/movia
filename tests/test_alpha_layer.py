"""MEDIA-02: vídeo com transparência (ProRes 4444 com alfa) só em camada `type: "video"`.

Prova, com FFmpeg real:
- a inspeção aceita ProRes 4444 com alfa só quando `allow_alpha_layer` é pedido, e recusa ProRes sem alfa;
- o plano aceita a fonte com alfa em camada de vídeo e a recusa como vídeo-base de segmento;
- a fonte com alfa nunca é elegível ao proxy explícito (o `proxy build` é H.264 e perderia a transparência); na revisão
  ela recebe o proxy automático em ProRes 4444 com alfa (2.24.0), com o alfa conferido contra o original reduzido;
- a full compõe a camada com transparência: o quadrado opaco aparece e o resto mostra o vídeo de baixo.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest

from editor.contracts import CliError
from editor.media import inspect_source
from editor.render import proxy as proxy_module
from editor.render.proxy import _is_eligible
from tests.support import require_fixtures, require_tools
from tests.test_full_render import (
    WORKFLOW_PLAN,
    WORKFLOW_SOURCES,
    approve_workflow,
    copy_workflow,
    run_module,
    workspace_tempdir,
)

# quadrado vermelho opaco no canto superior esquerdo de um quadro transparente (do tamanho do fixture, 320 x 180)
QUADRADO = (40, 30, 80, 60)       # x, y, largura, altura


def make_alpha_mov(path: Path, *, alpha: bool = True, seconds: float = 2.0) -> None:
    """Gera um ProRes 4444 (com alfa) ou 422 (sem alfa) de 320 x 180 a 25 qps."""

    x, y, w, h = QUADRADO
    pix = "yuva444p10le" if alpha else "yuv422p10le"
    profile = "4444" if alpha else "standard"
    # o `format=rgba` fica no mesmo grafo da fonte `color` (em `-vf` separado a fonte já sai yuv420p, sem alfa, e o
    # "transparente" vira preto opaco), e o `replace=1` grava o alfa do quadrado (sem ele o drawbox só mistura a cor
    # e o quadrado continua transparente)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=c=black@0.0:s=320x180:r=25:d={seconds},format=rgba,"
         f"drawbox=x={x}:y={y}:w={w}:h={h}:color=red@1.0:t=fill:replace=1",
         "-c:v", "prores_ks", "-profile:v", profile, "-pix_fmt", pix, str(path)],
        check=True,
    )


def make_large_alpha_mov(path: Path, *, seconds: float = 2.0) -> None:
    """ProRes 4444 com alfa de 1920 x 1080 a 25 qps (acima do teto do proxy): quadrado opaco em fundo transparente."""

    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=c=black@0.0:s=1920x1080:r=25:d={seconds},format=rgba,"
         "drawbox=x=240:y=180:w=480:h=360:color=red@1.0:t=fill:replace=1",
         "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", str(path)],
        check=True,
    )


def alpha_psnr(original: Path, reduced: Path, directory: Path) -> float:
    """PSNR médio do canal alfa entre o original reduzido ao tamanho do proxy e o proxy (`psnr` do FFmpeg)."""

    stats = directory / "psnr.txt"
    width, height = (int(value) for value in subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0",
         str(reduced)], check=True, capture_output=True, text=True).stdout.strip().split(","))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(original), "-i", str(reduced), "-filter_complex",
         f"[0:v]scale={width}:{height},format=yuva444p,alphaextract,format=gray[a];"
         f"[1:v]format=yuva444p,alphaextract,format=gray[b];[a][b]psnr=stats_file={stats.name}",
         "-f", "null", "-"], check=True, cwd=directory,
    )
    values = [float(field.split(":")[1]) if field.split(":")[1] != "inf" else 100.0
              for line in stats.read_text(encoding="utf-8").splitlines() for field in line.split() if field.startswith("psnr_y:")]
    return sum(values) / len(values)


def frame_rgb(video: Path, at_s: float) -> bytes:
    """Um quadro RGB24 cru da full no instante dado."""

    return subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{at_s}", "-i", str(video), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True,
    ).stdout


def pixel(frame: bytes, x: int, y: int, width: int = 320) -> tuple[int, int, int]:
    i = (y * width + x) * 3
    return frame[i], frame[i + 1], frame[i + 2]


def add_alpha_layer(workdir: Path, *, as_segment: bool = False) -> None:
    """Põe o MOV com alfa como camada de tela inteira de 0,25 s a 1,0 s (ou, com `as_segment`, como vídeo-base)."""

    make_alpha_mov(workdir / "sources" / "grafico.mov")
    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    document["sources"].append({"id": "grafico", "kind": "video", "path": "sources/grafico.mov"})
    if as_segment:
        document["segments"][0]["video"]["source_id"] = "grafico"
    else:
        document["layers"].append({
            "type": "video", "start_s": 0.25, "end_s": 1.0, "x": 0, "y": 0, "width": 1, "height": 1,
            "source_id": "grafico", "in_s": 0.0, "out_s": 0.75, "fit": "contain",
        })
    (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")


class AlphaLayerTests(unittest.TestCase):
    """Contrato e composição da camada de vídeo com transparência."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_PLAN, WORKFLOW_SOURCES)

    def test_inspection_accepts_prores_4444_alpha_only_when_requested(self) -> None:
        with workspace_tempdir() as workdir:
            com_alfa, sem_alfa = workdir / "com-alfa.mov", workdir / "sem-alfa.mov"
            make_alpha_mov(com_alfa)
            make_alpha_mov(sem_alfa, alpha=False)

            metadata = inspect_source(com_alfa, require_audio=False, allow_alpha_layer=True)
            self.assertTrue(metadata.video_alpha)
            self.assertEqual(metadata.video_codec, "prores")
            self.assertEqual((metadata.video_width, metadata.video_height), (320, 180))

            # sem o pedido explícito (análise, frames, transcrição) o ProRes continua fora
            with self.assertRaises(CliError) as recusa:
                inspect_source(com_alfa, require_audio=False)
            self.assertEqual(recusa.exception.code, "MEDIA_UNSUPPORTED")
            # ProRes sem canal alfa não é o formato de camada transparente
            with self.assertRaises(CliError) as sem:
                inspect_source(sem_alfa, require_audio=False, allow_alpha_layer=True)
            self.assertEqual(sem.exception.code, "MEDIA_UNSUPPORTED")

    def test_plan_accepts_alpha_layer_and_rejects_alpha_as_segment_video(self) -> None:
        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            add_alpha_layer(workdir)
            ok = run_module("plan", "validate", "--workdir", str(workdir.resolve()), "--json")
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            fontes = {f["id"]: f for f in json.loads(ok.stdout)["data"]["sources"]}
            self.assertIs(fontes["grafico"].get("video_alpha"), True)
            self.assertNotIn("video_alpha", fontes["main"])          # registro das fontes comuns não muda
            self.assertFalse(_is_eligible({**fontes["grafico"], "video_width": 2688, "video_height": 1512}))

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            add_alpha_layer(workdir, as_segment=True)
            recusa = run_module("plan", "validate", "--workdir", str(workdir.resolve()), "--json")
            self.assertNotEqual(recusa.returncode, 0)
            self.assertEqual(json.loads(recusa.stdout)["error"]["code"], "PLAN_INVALID")

    def test_the_review_proxy_of_an_alpha_source_is_prores_4444_and_keeps_the_alpha(self) -> None:
        """Proxy automático da revisão (2.24.0): ProRes 4444 com alfa, mesmos pacotes e tempos, alfa igual ao do original.

        Sem ele cada janela que cruza uma camada de motion decodificava o ProRes 2688x1512 inteiro (S04E52: 1,7 a 2,5 s
        por janela contra 0,5 a 0,7 s sem camada).
        """

        with workspace_tempdir() as workdir:
            source, staging = workdir / "camada.mov", workdir / "proxy.mov"
            make_large_alpha_mov(source)
            record = {"kind": "video", "video_alpha": True, "video_width": 1920, "video_height": 1080}
            self.assertTrue(proxy_module.is_review_eligible(record))
            self.assertFalse(_is_eligible(record), "o proxy explícito H.264 continua sem aceitar alfa")
            arguments = proxy_module._ffmpeg_arguments(source, staging, gpu=True, alpha=True)
            self.assertNotIn("-hwaccel", arguments, "fonte com alfa nunca passa pelo NVDEC (MEDIA-02)")
            subprocess.run(["ffmpeg", *arguments], check=True)
            original = proxy_module._probe_video_stream(source, 2.0)
            reduced = proxy_module._probe_video_stream(staging, 2.0)
            proxy_module._verify_proxy(original, reduced, alpha=True)
            self.assertEqual((reduced.codec, reduced.width, reduced.height), ("prores", 1280, 720))
            self.assertGreater(alpha_psnr(source, staging, workdir), 40.0, "o alfa do proxy não é o do original")
            with self.assertRaises(proxy_module._ProxyFailure):
                proxy_module._verify_proxy(original, reduced, alpha=False)
            without_alpha = proxy_module._VideoStream(**{**reduced.__dict__, "pix_fmt": "yuv422p10le"})
            with self.assertRaises(proxy_module._ProxyFailure, msg="proxy que perdeu o alfa tem de ser recusado"):
                proxy_module._verify_proxy(original, without_alpha, alpha=True)

    def test_full_composes_alpha_layer_over_base_video(self) -> None:
        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            antes = workdir / "antes"
            antes.mkdir()
            approve_workflow(workdir)
            base = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            self.assertEqual(base.returncode, 0, base.stderr)
            shutil.move(str(workdir / "full.mp4"), antes / "full.mp4")

            add_alpha_layer(workdir)
            approve_workflow(workdir)
            result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["data"]["layer_count"], 2)

            com, sem = frame_rgb(workdir / "full.mp4", 0.6), frame_rgb(antes / "full.mp4", 0.6)
            x, y, w, h = QUADRADO
            r, g, b = pixel(com, x + w // 2, y + h // 2)
            self.assertGreater(r, 200)                                # quadrado opaco vermelho
            self.assertLess(max(g, b), 60)
            # fora do quadrado, a camada é transparente: o quadro é o da full sem a camada
            for px, py in ((250, 140), (10, 170), (300, 20)):
                for canal_com, canal_sem in zip(pixel(com, px, py), pixel(sem, px, py)):
                    self.assertLessEqual(abs(canal_com - canal_sem), 6)
            # fora do intervalo da camada (1,5 s) o quadrado não aparece
            depois = frame_rgb(workdir / "full.mp4", 1.5)
            self.assertNotEqual(pixel(depois, x + w // 2, y + h // 2), (r, g, b))

    def test_preview_composes_alpha_layer(self) -> None:
        """A preview usa o mesmo grafo da revisão ao vivo (UI-01): a transparência chega a ela também."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            add_alpha_layer(workdir)
            result = run_module("render", "preview", "--workdir", str(workdir.resolve()), "--json")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            quadro = frame_rgb(workdir / "preview.mp4", 0.6)
            x, y, w, h = QUADRADO
            r, g, b = pixel(quadro, x + w // 2, y + h // 2)
            self.assertGreater(r, 200)
            self.assertLess(max(g, b), 60)
            fr, fg, fb = pixel(quadro, 250, 140)                     # fora do quadrado: o azul do vídeo-base
            self.assertGreater(fb, 150)
            self.assertLess(max(fr, fg), 60)

    def test_gpu_decode_is_never_requested_for_alpha_source(self) -> None:
        """Com `--accel gpu`, as entradas H.264/HEVC recebem `-hwaccel` e a ProRes com alfa não (sem NVDEC)."""

        from types import SimpleNamespace
        from editor.render.preview import _build_ffmpeg_arguments

        graph = SimpleNamespace(input_source_ids=("main", "grafico"), input_windows=None,
                                video_label="vout", audio_label="aout")
        records = [{"id": "main", "kind": "video", "path": "main.mp4"},
                   {"id": "grafico", "kind": "video", "path": "grafico.mov", "video_alpha": True}]
        args = _build_ffmpeg_arguments(graph, records, Path("saida.mp4"), filter_script=Path("f.txt"),
                                       duration_seconds=1.0, frame_rate=25.0, accel="gpu")
        entradas = args[: args.index("main.mp4") + 1], args[args.index("main.mp4") + 1: args.index("grafico.mov") + 1]
        self.assertIn("-hwaccel", entradas[0])
        self.assertNotIn("-hwaccel", entradas[1])


if __name__ == "__main__":
    unittest.main()
