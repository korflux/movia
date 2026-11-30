"""Phase 21, passo 2: verificação dos fatos do FFmpeg em que o grafo de cor da phase se apoia.

Cada teste prova, com o FFmpeg local, uma premissa que o passo 5 (grafo único de cor) assume. Se uma delas
deixar de valer, a decisão correspondente da spec muda; por isso são sondagens separadas, nomeadas pelo fato:

1. `lut3d` com `LUT_3D_SIZE` 2 e 65 inverte o cinza como a conta de faixa limitada prevê (o filtro converte o
   quadro para RGB de faixa cheia, aplica a LUT e volta): `Y_saida = 251 - Y_entrada` no cinza.
2. O caminho do `.cube` escapado por `_escape_filter_value` entre aspas simples funciona pelo transporte real
   (`-/filter_complex` por arquivo), inclusive com espaço, acento, vírgula, colchetes, ponto e vírgula e aspa.
3. `format=yuv420p` NÃO converte a faixa (0 e 255 ficam); `scale=out_range=tv` leva 0 e 255 a 16 e 235, também
   depois do `-hwaccel cuda` (NVDEC) e sobre o proxy de uma fonte `yuvj420p`, que o proxy atual mantém
   `yuvj420p`/pc, de CPU e de GPU.
4. A marcação BT.709/tv do MP4 sai de `setparams` no grafo (CPU e NVENC); sem ele o MP4 não declara cor.
5. `mix` com pesos mistura original e invertido em 8 e 10 bits (intensidade do `look`).
6. Controle: a ida e volta RGB sem LUT (`gbrp` e de volta) é exata no cinza e desvia a cor saturada; a LUT
   identidade deve ficar a no máximo 2 unidades do controle, e o desvio contra a fonte é o da conversão, não da LUT.

As fontes e os `.cube` são gerados aqui, numa pasta descartável `tmp-color-probe-<uuid4>`. FFmpeg ausente falha o
teste; só GPU ausente pula (os casos de NVDEC, proxy de GPU e NVENC), com motivo explícito.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest
from uuid import uuid4

from editor import dependencies
from editor.render.ffmpeg_graph import _escape_filter_value
from editor.render.proxy import _ffmpeg_arguments as proxy_arguments
from tests.support import remove_tree, require_tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 64, 32
GPU_PRESENT = bool(shutil.which("nvidia-smi") and dependencies.gpu_acceleration_available())
GPU_REASON = "GPU ausente: nvidia-smi ou FFmpeg sem NVENC e CUDA"

# Pixels amostrados: metade esquerda e metade direita do quadro, na linha do meio.
LEFT, RIGHT, MIDDLE = 8, 56, HEIGHT // 2
TV_BLACK, TV_WHITE = 16, 235


def write_cube(path: Path, size: int, *, invert: bool) -> None:
    """`.cube` 3D de tamanho `size`: identidade ou inversão (1 - x), com o canal vermelho variando mais rápido."""

    lines = [f"LUT_3D_SIZE {size}"]
    last = size - 1
    for blue in range(size):
        for green in range(size):
            for red in range(size):
                values = (red / last, green / last, blue / last)
                lines.append(" ".join(f"{(1 - v) if invert else v:.6f}" for v in values))
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


class ColorProbeCase(unittest.TestCase):
    """Base: pasta descartável e execução do FFmpeg com saída bruta."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.root = PROJECT_ROOT / f"tmp-color-probe-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(remove_tree, cls.root)

    @staticmethod
    def ffmpeg(*arguments: str) -> bytes:
        """Roda o FFmpeg e devolve o stdout; falha com o stderr (curto) se o comando não terminar bem."""

        result = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", *arguments],
                                capture_output=True)
        if result.returncode != 0:
            raise AssertionError(f"ffmpeg falhou ({result.returncode}): {result.stderr.decode(errors='replace')[:400]}")
        return result.stdout

    @staticmethod
    def stream(path: Path) -> dict[str, str]:
        """Campos de cor e formato do primeiro vídeo, pelo FFprobe."""

        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=pix_fmt,color_range,color_space,color_transfer,color_primaries", "-of", "json", str(path)],
            capture_output=True, text=True, check=True,
        )
        return json.loads(result.stdout)["streams"][0]

    def raw_frame(self, *arguments: str, pix_fmt: str = "yuv420p", width: int = WIDTH, height: int = HEIGHT) -> bytes:
        """Primeiro quadro do comando como `rawvideo` no formato dado."""

        return self.ffmpeg(*arguments, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", pix_fmt, "-")

    @staticmethod
    def luma(frame: bytes, x: int, y: int = MIDDLE, width: int = WIDTH) -> int:
        return frame[y * width + x]

    @staticmethod
    def chroma(frame: bytes, plane: int, x: int, y: int = MIDDLE, width: int = WIDTH, height: int = HEIGHT) -> int:
        """Amostra de U (`plane` 0) ou V (`plane` 1) de um `yuv420p` de 8 bits."""

        offset = width * height + plane * (width // 2) * (height // 2)
        return frame[offset + (y // 2) * (width // 2) + x // 2]

    def full_range_source(self, name: str, width: int = WIDTH, height: int = HEIGHT) -> Path:
        """H.264 `yuvj420p` (faixa cheia) com Y 0 na metade esquerda e Y 255 na direita, croma neutro."""

        path = self.root / name
        self.ffmpeg(
            "-y", "-f", "lavfi", "-i",
            f"color=c=gray:s={width}x{height}:r=25:d=0.4,format=yuvj420p,"
            f"geq=lum='if(lt(X,{width // 2}),0,255)':cb=128:cr=128",
            "-c:v", "libx264", "-pix_fmt", "yuvj420p", str(path),
        )
        return path


class LutProbeTests(ColorProbeCase):
    """Fatos 1, 2 e 6: `lut3d` nos tamanhos extremos, caminho escapado e a ida e volta RGB."""

    GRAY = "color=c=0x404040:s=64x32:r=25:d=0.1,format=yuv420p"

    def test_lut3d_inverts_gray_with_the_smallest_and_largest_size(self) -> None:
        """`LUT_3D_SIZE` 2 e 65 são aceitos e invertem o cinza: Y_saida = 251 - Y_entrada, com no máximo 1 de erro."""

        original = self.luma(self.raw_frame("-f", "lavfi", "-i", self.GRAY), LEFT)
        for size in (2, 17, 65):
            with self.subTest(size=size):
                cube = self.root / f"inv{size}.cube"
                write_cube(cube, size, invert=True)
                graph = f"{self.GRAY},lut3d=file='{_escape_filter_value(str(cube))}',format=yuv420p"
                frame = self.raw_frame("-f", "lavfi", "-i", graph)
                self.assertLessEqual(abs(self.luma(frame, LEFT) - (251 - original)), 1)

    def test_escaped_path_works_through_the_filter_script_transport(self) -> None:
        """O caminho absoluto entre aspas e escapado por `_escape_filter_value` chega ao `lut3d` por `-/filter_complex`."""

        for folder in ("pasta simples", "pasta com acento é", "a'b, [c]; d%x"):
            with self.subTest(folder=folder):
                directory = self.root / folder
                directory.mkdir()
                cube = directory / "inv.cube"
                write_cube(cube, 2, invert=True)
                script = self.root / "grafo.txt"
                script.write_text(
                    f"{self.GRAY},lut3d=file='{_escape_filter_value(str(cube))}',format=yuv420p[v]", encoding="utf-8"
                )
                frame = self.ffmpeg(
                    dependencies.ffmpeg_filter_option(), str(script), "-map", "[v]",
                    "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-",
                )
                self.assertGreater(self.luma(frame, LEFT), 150, "a LUT de inversão não foi aplicada")

    def test_rgb_round_trip_control_and_identity_lut(self) -> None:
        """Controle: a ida e volta RGB é exata no cinza e desvia a cor saturada; a LUT identidade fica a 2 do controle."""

        saturated = "color=c=0xC03020:s=64x32:r=25:d=0.1,format=yuv420p"
        gray_source = self.raw_frame("-f", "lavfi", "-i", self.GRAY)
        saturated_source = self.raw_frame("-f", "lavfi", "-i", saturated)
        for size in (2, 65):
            cube = self.root / f"id{size}.cube"
            write_cube(cube, size, invert=False)
            lut = f"lut3d=file='{_escape_filter_value(str(cube))}'"
            with self.subTest(size=size):
                gray_control = self.raw_frame("-f", "lavfi", "-i", f"{self.GRAY},format=gbrp,format=yuv420p")
                gray_lut = self.raw_frame("-f", "lavfi", "-i", f"{self.GRAY},{lut},format=yuv420p")
                self.assertEqual(self.luma(gray_control, LEFT), self.luma(gray_source, LEFT))
                self.assertLessEqual(abs(self.luma(gray_lut, LEFT) - self.luma(gray_source, LEFT)), 1)

                control = self.raw_frame("-f", "lavfi", "-i", f"{saturated},format=gbrp,format=yuv420p")
                through_lut = self.raw_frame("-f", "lavfi", "-i", f"{saturated},{lut},format=yuv420p")
                for plane in (0, 1):
                    self.assertLessEqual(
                        abs(self.chroma(through_lut, plane, LEFT) - self.chroma(control, plane, LEFT)), 2,
                        "a LUT identidade deve ficar a 2 unidades do controle sem LUT",
                    )
                    # O desvio contra a fonte existe (conversão YUV-RGB-YUV de 8 bits) e cabe na tolerância 8 do A3.
                    self.assertLessEqual(
                        abs(self.chroma(through_lut, plane, LEFT) - self.chroma(saturated_source, plane, LEFT)), 8
                    )


class RangeProbeTests(ColorProbeCase):
    """Fato 3: a faixa cheia vira faixa de TV por `scale=out_range=tv`, em todas as leituras."""

    def sample(self, *arguments: str, width: int = WIDTH, height: int = HEIGHT) -> tuple[int, int]:
        frame = self.raw_frame(*arguments, width=width, height=height)
        return self.luma(frame, 4, height // 2, width), self.luma(frame, width - 4, height // 2, width)

    def test_format_does_not_convert_the_range_but_scale_does(self) -> None:
        """`format=yuv420p` deixa 0 e 255; `scale=out_range=tv` dá 16 e 235 (com `in_range` explícito também)."""

        source = self.full_range_source("cheia.mp4")
        self.assertEqual((self.stream(source)["pix_fmt"], self.stream(source)["color_range"]), ("yuvj420p", "pc"))
        self.assertEqual(self.sample("-i", str(source), "-vf", "format=yuv420p"), (0, 255))
        for filtro in ("scale=out_range=tv,format=yuv420p", "scale=in_range=pc:out_range=tv,format=yuv420p"):
            with self.subTest(filtro=filtro):
                self.assertEqual(self.sample("-i", str(source), "-vf", filtro), (TV_BLACK, TV_WHITE))

    @unittest.skipUnless(GPU_PRESENT, GPU_REASON)
    def test_range_conversion_still_applies_after_nvdec(self) -> None:
        """Depois do `-hwaccel cuda` o quadro volta à RAM e o mesmo `scale` converte a faixa."""

        source = self.full_range_source("cheia-gpu.mp4")
        self.assertEqual(
            self.sample("-hwaccel", "cuda", "-i", str(source), "-vf", "scale=out_range=tv,format=yuv420p"),
            (TV_BLACK, TV_WHITE),
        )

    def test_proxy_of_a_full_range_source_keeps_the_range_and_the_scale_converts_it(self) -> None:
        """O proxy de CPU (e o de GPU, com GPU) de uma fonte `yuvj420p` continua `yuvj420p`/pc; o `scale` o leva a 16 e 235."""

        big = self.full_range_source("grande.mp4", 1_920, 1_080)
        for gpu in (False, True):
            if gpu and not GPU_PRESENT:
                continue
            with self.subTest(gpu=gpu):
                proxy = self.root / f"proxy{int(gpu)}.mp4"
                self.ffmpeg(*proxy_arguments(big, proxy, gpu=gpu))
                self.assertEqual((self.stream(proxy)["pix_fmt"], self.stream(proxy)["color_range"]), ("yuvj420p", "pc"))
                self.assertEqual(
                    self.sample("-i", str(proxy), "-vf", "scale=out_range=tv,format=yuv420p", width=1_280, height=720),
                    (TV_BLACK, TV_WHITE),
                )


class MarkingAndMixProbeTests(ColorProbeCase):
    """Fatos 4 e 5: marcação BT.709/tv por `setparams` e mistura por pesos."""

    MARK = "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"
    EXPECTED = {"color_range": "tv", "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}

    def test_setparams_marks_the_mp4_and_without_it_nothing_is_declared(self) -> None:
        """Com `setparams` no fim do grafo o MP4 declara BT.709/tv; sem ele não declara cor alguma (CPU)."""

        source = "color=c=gray:s=64x32:r=25:d=0.4,format=yuv420p"
        marked, plain = self.root / "marcado.mp4", self.root / "sem-marca.mp4"
        self.ffmpeg("-y", "-f", "lavfi", "-i", f"{source},{self.MARK}", "-c:v", "libx264", str(marked))
        self.ffmpeg("-y", "-f", "lavfi", "-i", source, "-c:v", "libx264", str(plain))
        stream = self.stream(marked)
        self.assertEqual({key: stream.get(key) for key in self.EXPECTED}, self.EXPECTED)
        self.assertEqual({self.stream(plain).get(key, "unknown") for key in self.EXPECTED}, {"unknown"})

    @unittest.skipUnless(GPU_PRESENT, GPU_REASON)
    def test_setparams_marks_the_nvenc_output_too(self) -> None:
        """O NVENC também escreve a marcação (canvas acima do mínimo do encoder)."""

        path = self.root / "marcado-gpu.mp4"
        self.ffmpeg("-y", "-f", "lavfi", "-i", f"color=c=gray:s=320x180:r=25:d=0.4,format=yuv420p,{self.MARK}",
                    "-c:v", "h264_nvenc", str(path))
        stream = self.stream(path)
        self.assertEqual({key: stream.get(key) for key in self.EXPECTED}, self.EXPECTED)

    def test_mix_weights_blend_original_and_inverted_in_8_and_10_bits(self) -> None:
        """`mix=weights` com 0, 0,5 e 1 de intensidade devolve o original, o ponto médio e o invertido, em 8 e 10 bits."""

        cube = self.root / "inv-mix.cube"
        write_cube(cube, 17, invert=True)
        lut = f"lut3d=file='{_escape_filter_value(str(cube))}'"
        for pix_fmt, size, scale in (("yuv420p", 1, 1), ("yuv420p10le", 2, 4)):
            results = {}
            for intensity in (0.0, 0.5, 1.0):
                graph = (
                    f"color=c=0x404040:s=64x32:r=25:d=0.1,format={pix_fmt},split[a][b];[b]{lut},format={pix_fmt}[c];"
                    f"[a][c]mix=inputs=2:weights='{1 - intensity:.4f} {intensity:.4f}',format={pix_fmt}[v]"
                )
                frame = self.ffmpeg("-filter_complex", graph, "-map", "[v]", "-frames:v", "1", "-f", "rawvideo",
                                    "-pix_fmt", pix_fmt, "-")
                results[intensity] = int.from_bytes(frame[LEFT * size + MIDDLE * WIDTH * size:][:size], "little") / scale
            with self.subTest(pix_fmt=pix_fmt):
                original, inverted = results[0.0], results[1.0]
                self.assertGreater(inverted - original, 40, "o look de inversão deve mudar o quadro")
                self.assertLessEqual(abs(results[0.5] - (original + inverted) / 2), 2)


if __name__ == "__main__":
    unittest.main()
