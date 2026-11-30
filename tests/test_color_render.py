"""Phase 21, passo 5: cor no grafo único da revisão, da preview e da full (faixa cheia, LUT, look e marcação BT.709/tv).

Cobre, com render real e pixels medidos (a preservação do plano sem cor está em `tests/test_color_preservation.py`):

- A2: fonte H.264 `yuvj420p` com Y 0 e Y 255; a full, a preview e a revisão `full` saem perto de Y 16 e Y 235 e o MP4
  declara BT.709/tv.
- A3: fonte HEVC 10 bits e `input_lut` de inversão; cada patch sai invertido (tolerância 8 por canal, a de
  `tests/test_hevc_sources.py`); com a LUT identidade a saída fica a até 8 do mesmo plano sem LUT, o desvio medido da
  conversão YUV-RGB-YUV de 8 bits (`tests/test_color_probe.py`).
- A4: a mesma fonte com `input_lut` em um segmento e em uma camada `type: "video"`; a LUT aparece nos dois usos.
- A5: `look` de inversão em um trecho com `intensity` 0, 0,5 e 1: igual ao sem look, no meio entre original e invertido
  e invertido; o outro trecho não muda.
- A6: `input_lut` e `look` no mesmo trecho: a LUT de conversão vem antes do look.
- A13: com `input_lut` e `look`, o quadro da revisão `full` (inclusive numa janela iniciada no meio do trecho) é igual,
  byte a byte, ao do mesmo instante do grafo da full.

As fontes e os `.cube` são gerados aqui (`ffmpeg -f lavfi`, patches de cor conhecida), numa pasta descartável
`tmp-color-render-<uuid4>`. Os valores esperados saem da conta BT.709 de faixa de TV, escrita à parte do código do
produto, e não de outra execução dele.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest
from uuid import uuid4

from editor import dependencies
from editor.integrity.approval import approve_workdir
from editor.plan.validation import load_validated_plan
from editor.render.ffmpeg_graph import build_ffmpeg_graph
from editor.render.full import render_full
from editor.render.live import live_arguments, prepare_review_video
from editor.render.preview import _build_ffmpeg_arguments, render_preview
from tests.support import remove_tree, require_tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 320, 180
CENTERS = ((WIDTH // 4, HEIGHT // 4), (3 * WIDTH // 4, HEIGHT // 4), (WIDTH // 4, 3 * HEIGHT // 4), (3 * WIDTH // 4, 3 * HEIGHT // 4))
"""Centro de cada um dos quatro patches (2x2) do quadro."""

GRAYS = ((60, 128, 128), (100, 128, 128), (140, 128, 128), (200, 128, 128))
SATURATED_RGB = ((0.8, 0.2, 0.2), (0.2, 0.3, 0.8))
"""Vermelho e azul saturados dentro da gama RGB: um patch fora dela (como Y 41, U 240, V 110) é cortado na ida a RGB e
desvia da fonte mesmo com a LUT identidade, o que mede a gama e não a conversão."""

TOLERANCE = 8
SEGMENT_S = 0.6


# --- A conta de referência (BT.709, faixa de TV, 8 bits), independente do produto ---------------------


def yuv_to_rgb(y: float, u: float, v: float) -> tuple[float, float, float]:
    luma, blue, red = (y - 16) / 219, (u - 128) / 224, (v - 128) / 224
    return (luma + 1.5748 * red, luma - 0.1873 * blue - 0.4681 * red, luma + 1.8556 * blue)


def rgb_to_yuv(r: float, g: float, b: float) -> tuple[float, float, float]:
    r, g, b = (min(1.0, max(0.0, value)) for value in (r, g, b))
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return (16 + 219 * luma, 128 + 224 * (b - luma) / 1.8556, 128 + 224 * (r - luma) / 1.5748)


def through(patch: tuple[int, int, int], *transforms) -> tuple[float, float, float]:
    """`(Y, U, V)` de saída do patch depois de cada transformação por canal RGB, em ordem."""

    rgb = tuple(min(1.0, max(0.0, value)) for value in yuv_to_rgb(*patch))
    for transform in transforms:
        rgb = tuple(transform(value) for value in rgb)
    return rgb_to_yuv(*rgb)


COLORS = ((100, 128, 128), (180, 128, 128), *(tuple(round(v) for v in rgb_to_yuv(*rgb)) for rgb in SATURATED_RGB))
"""Patches `(Y, U, V)` de 8 bits em faixa de TV: dois cinzas (neutros) e os dois saturados de `SATURATED_RGB`."""


def invert(value: float) -> float:
    return 1.0 - value


def halve(value: float) -> float:
    return 0.5 * value


def write_cube(path: Path, transform, size: int = 17) -> None:
    """`.cube` 3D de `size`^3 linhas com `transform` aplicado a cada canal (vermelho varia mais rápido)."""

    last = size - 1
    lines = [f"LUT_3D_SIZE {size}"]
    for blue in range(size):
        for green in range(size):
            for red in range(size):
                lines.append(" ".join(f"{transform(value / last):.6f}" for value in (red, green, blue)))
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


# --- Fontes e amostragem ---------------------------------------------------------------------------


def make_patch_source(
    path: Path, patches: tuple[tuple[int, int, int], ...], *, codec: str, pix_fmt: str,
    tagged: bool = True, full_range: bool = False,
) -> None:
    """Fonte sem áudio de 1,6 s em 25 quadros por segundo com quatro patches planos `(Y, U, V)`, um por quadrante.

    O `geq` escreve os valores direto nos planos (YUV de 8 bits); o encoder converte para `pix_fmt` (só a profundidade) e
    `tagged` marca a fonte como BT.709 (sem a marca ela é tratada como BT.709 pelo plano).
    """

    def plane(index: int) -> str:
        a, b, c, d = (patch[index] for patch in patches)
        return f"if(lt(X,W/2),if(lt(Y,H/2),{a},{c}),if(lt(Y,H/2),{b},{d}))"

    # Os valores vão direto aos planos e as marcas entram como propriedade do quadro (`setparams`): marcar pelas opções do
    # encoder faria o `scale` automático converter a matriz e a faixa, e os patches deixariam de ser os declarados.
    base_format = "yuvj420p" if full_range else "yuv420p"
    tags = (["colorspace=bt709"] if tagged else []) + [f"range={'pc' if full_range else 'tv'}"]
    source = (
        f"color=c=gray:s={WIDTH}x{HEIGHT}:r=25:d=1.6,format={base_format},"
        f"geq=lum='{plane(0)}':cb='{plane(1)}':cr='{plane(2)}',setparams={':'.join(tags)}"
    )
    arguments = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source,
                 "-c:v", codec, "-pix_fmt", pix_fmt, "-an"]
    if codec == "libx265":
        arguments += ["-preset", "ultrafast", "-x265-params", "log-level=error"]
    subprocess.run([*arguments, str(path)], check=True, capture_output=True)


def yuv_frame(arguments: list[str]) -> bytes:
    """Primeiro quadro da saída do comando (FFmpeg com `-f rawvideo -pix_fmt yuv420p`) como bytes."""

    result = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", *arguments],
                            capture_output=True, check=True)
    return result.stdout


def mp4_frame(path: Path, at_s: float) -> bytes:
    """Quadro `yuv420p` do MP4 no instante `at_s`."""

    return yuv_frame(["-ss", str(at_s), "-i", str(path), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"])


def sample(frame: bytes, center: tuple[int, int]) -> tuple[int, int, int]:
    """`(Y, U, V)` do quadro `yuv420p` de `WIDTH x HEIGHT` no ponto `center`."""

    x, y = center
    chroma = (WIDTH // 2) * (HEIGHT // 2)
    luma_plane = WIDTH * HEIGHT
    offset = (y // 2) * (WIDTH // 2) + x // 2
    return frame[y * WIDTH + x], frame[luma_plane + offset], frame[luma_plane + chroma + offset]


def plan_document(sources: list[dict], segments: list[dict], layers: list[dict] | None = None) -> dict:
    """Plano 16:9 sem áudio, sem normalização e sem cortes."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": sources,
        "segments": segments,
        "cuts": [],
        "layers": layers or [],
        "audio_processing": {
            "normalize_loudness": False, "target_lufs": -16,
            "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False,
        },
    }


def trecho(source_id: str, start: float = 0.0, **video: object) -> dict:
    """Segmento mudo de `SEGMENT_S` segundos da fonte, com campos extras (`look`) em `video`."""

    return {
        "video": {"source_id": source_id, "in_s": start, "out_s": start + SEGMENT_S, "fit": "preserve", **video},
        "audio": {"mode": "mute", "tracks": []},
    }


class ColorRenderCase(unittest.TestCase):
    """Base: fontes de patches e `.cube` gerados uma vez, trabalho descartável por teste."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.base = PROJECT_ROOT / f"tmp-color-render-{uuid4().hex}"
        cls.assets = cls.base / "assets"
        cls.assets.mkdir(parents=True)
        cls.addClassCleanup(remove_tree, cls.base)
        write_cube(cls.assets / "invert.cube", invert)
        write_cube(cls.assets / "identity.cube", lambda value: value)
        write_cube(cls.assets / "halve.cube", halve)
        cls.sources: dict[str, Path] = {}

    @classmethod
    def source(cls, name: str, patches, *, codec: str = "libx264", pix_fmt: str = "yuv420p", **options) -> str:
        path = cls.assets / f"{name}.mp4"
        make_patch_source(path, patches, codec=codec, pix_fmt=pix_fmt, **options)
        cls.sources[name] = path
        return name

    def workdir(self, document: dict, *source_names: str) -> Path:
        """Trabalho com as fontes pedidas em `sources/`, os `.cube` em `luts/` e o `plan.json` dado."""

        root = self.base / f"trabalho-{uuid4().hex}"
        (root / "sources").mkdir(parents=True)
        (root / "luts").mkdir()
        for name in source_names:
            shutil.copy2(self.sources[name], root / "sources" / f"{name}.mp4")
        for cube in self.assets.glob("*.cube"):
            shutil.copy2(cube, root / "luts" / cube.name)
        (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        return root

    def render_pair(self, root: Path) -> tuple[Path, Path]:
        """Renderiza e devolve `(preview.mp4, full.mp4)`; a full passa pela aprovação."""

        render_preview(root)
        approve_workdir(root)
        render_full(root)
        return root / "preview.mp4", root / "full.mp4"

    def full_frame(self, document: dict, at_s: float, *sources: str) -> bytes:
        """Quadro da full do plano no instante dado."""

        root = self.workdir(document, *sources)
        render_preview(root)
        approve_workdir(root)
        render_full(root)
        return mp4_frame(root / "full.mp4", at_s)

    def assert_near(self, actual: tuple[int, int, int], expected: tuple[float, float, float], tolerance: float = TOLERANCE) -> None:
        for name, got, want in zip("YUV", actual, expected, strict=True):
            self.assertLessEqual(abs(got - want), tolerance, f"{name}: saída {got}, esperado {want:.1f}")

    def review_frames(self, root: Path, first_frame: int, count: int) -> list[bytes]:
        """Quadros `yuv420p` da revisão em `full` na janela `[first_frame, first_frame + count)`, pelo mesmo grafo."""

        document, validation = load_validated_plan(root)
        state = prepare_review_video(root, document, validation, first_frame, count, "full")
        script = root / "review-filter.txt"
        script.write_text(state.graph.filter_complex, encoding="utf-8")
        output = ["-map", f"[{state.graph.video_label}]", "-frames:v", str(count), "-an", "-f", "rawvideo",
                  "-pix_fmt", "yuv420p", "pipe:1"]
        raw = yuv_frame(live_arguments(state, script, output))
        size = WIDTH * HEIGHT * 3 // 2
        return [raw[index * size:(index + 1) * size] for index in range(count)]

    def graph_frames(self, root: Path) -> list[bytes]:
        """Todos os quadros `yuv420p` do grafo da full (janelas de decode, canvas e comando da full), sem o encoder."""

        document, validation = load_validated_plan(root)
        graph = build_ffmpeg_graph(
            document, validation, canvas_width=validation["profile"]["full_width"],
            canvas_height=validation["profile"]["full_height"], windows=True,
        )
        script = root / "full-filter.txt"
        script.write_text(graph.filter_complex, encoding="utf-8")
        arguments = _build_ffmpeg_arguments(
            graph, validation["sources"], Path("saida.mp4"), filter_script=script,
            duration_seconds=float(validation["timeline"]["duration_seconds"]), frame_rate=25.0,
        )
        option = dependencies.ffmpeg_filter_option()
        raw = yuv_frame([*arguments[: arguments.index(option)], option, str(script), "-map", f"[{graph.video_label}]",
                         "-an", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"])
        size = WIDTH * HEIGHT * 3 // 2
        return [raw[index * size:(index + 1) * size] for index in range(len(raw) // size)]


class FullRangeTests(ColorRenderCase):
    """A2: faixa cheia vira faixa de TV na revisão, na preview e na full, e o MP4 declara BT.709/tv."""

    def test_a2_full_range_source_leaves_the_tv_range_in_full_preview_and_review(self) -> None:
        patches = ((0, 128, 128), (255, 128, 128), (0, 128, 128), (255, 128, 128))
        name = self.source("cheia", patches, pix_fmt="yuvj420p", full_range=True)
        root = self.workdir(plan_document([{"id": name, "kind": "video", "path": f"sources/{name}.mp4"}], [trecho(name)]), name)
        preview, full = self.render_pair(root)
        for label, path in (("preview", preview), ("full", full)):
            with self.subTest(artifact=label):
                frame = mp4_frame(path, 0.2)
                dark, light = sample(frame, CENTERS[0])[0], sample(frame, CENTERS[1])[0]
                self.assertAlmostEqual(dark, 16, delta=4)
                self.assertAlmostEqual(light, 235, delta=4)
                stream = json.loads(subprocess.run(
                    ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                     "stream=color_range,color_space,color_transfer,color_primaries", "-of", "json", str(path)],
                    capture_output=True, text=True, check=True).stdout)["streams"][0]
                self.assertEqual(
                    stream, {"color_range": "tv", "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}
                )
        with self.subTest(artifact="revisão full"):
            frame = self.review_frames(root, 5, 1)[0]
            self.assertAlmostEqual(sample(frame, CENTERS[0])[0], 16, delta=1)
            self.assertAlmostEqual(sample(frame, CENTERS[1])[0], 235, delta=1)


class LutRenderTests(ColorRenderCase):
    """A3, A4, A5, A6: LUT de conversão (segmento e camada) e look com intensidade."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.source("cores10", COLORS, codec="libx265", pix_fmt="yuv420p10le")
        cls.source("cores10-sem-marca", COLORS, codec="libx265", pix_fmt="yuv420p10le", tagged=False)
        cls.source("cinza", GRAYS)
        cls.source("fundo", ((128, 128, 128),) * 4)

    @staticmethod
    def entry(name: str, **extra: object) -> dict:
        return {"id": name, "kind": "video", "path": f"sources/{name}.mp4", **extra}

    def test_a3_inversion_lut_on_a_10_bit_hevc_source_inverts_each_patch(self) -> None:
        """A3: com `input_lut` de inversão cada patch sai invertido (marcada ou não como BT.709, pois sem marca vale 709)."""

        for name in ("cores10", "cores10-sem-marca"):
            with self.subTest(source=name):
                document = plan_document([self.entry(name, input_lut="luts/invert.cube")], [trecho(name)])
                frame = self.full_frame(document, 0.2, name)
                for patch, center in zip(COLORS, CENTERS, strict=True):
                    self.assert_near(sample(frame, center), through(patch, invert))

    def test_a3_identity_lut_matches_the_same_plan_without_lut_within_the_conversion_deviation(self) -> None:
        """A3: com LUT identidade a saída fica a até 8 do plano sem LUT (desvio da ida e volta YUV-RGB-YUV de 8 bits)."""

        name = "cores10"
        with_lut = self.full_frame(plan_document([self.entry(name, input_lut="luts/identity.cube")], [trecho(name)]), 0.2, name)
        plain = self.full_frame(plan_document([self.entry(name)], [trecho(name)]), 0.2, name)
        deviation = 0
        for center in CENTERS:
            deviation = max(deviation, *(abs(a - b) for a, b in zip(sample(with_lut, center), sample(plain, center), strict=True)))
        self.assertLessEqual(deviation, TOLERANCE)

    def test_a4_input_lut_applies_to_a_segment_and_to_a_video_layer_of_the_same_source(self) -> None:
        """A4: a LUT da fonte aparece no segmento e na camada de vídeo (fonte de cinzas, neutros em qualquer matriz)."""

        document = plan_document(
            [self.entry("cinza", input_lut="luts/invert.cube"), self.entry("fundo")],
            [trecho("cinza"), trecho("fundo", SEGMENT_S)],
            [{"type": "video", "start_s": SEGMENT_S, "end_s": 2 * SEGMENT_S, "x": 0.5, "y": 0.5, "width": 0.5,
              "height": 0.5, "source_id": "cinza", "in_s": 0, "out_s": SEGMENT_S, "fit": "contain"}],
        )
        root = self.workdir(document, "cinza", "fundo")
        render_preview(root)
        approve_workdir(root)
        render_full(root)
        in_segment = mp4_frame(root / "full.mp4", 0.2)
        in_layer = mp4_frame(root / "full.mp4", 0.9)
        for patch, center in zip(GRAYS, CENTERS, strict=True):
            self.assert_near(sample(in_segment, center), through(patch, invert), 4)
        # A camada ocupa o quadrante inferior direito e mostra a fonte inteira: o centro de cada patch dela.
        for patch, (x, y) in zip(GRAYS, CENTERS, strict=True):
            self.assert_near(sample(in_layer, (WIDTH // 2 + x // 2, HEIGHT // 2 + y // 2)), through(patch, invert), 4)
        self.assert_near(sample(in_layer, CENTERS[0]), (128, 128, 128), 4)

    def test_a5_look_intensity_zero_half_and_one_and_other_segments_unchanged(self) -> None:
        """A5: intensidade 0 = sem look, 0,5 = meio entre original e invertido, 1 = invertido; o outro trecho não muda."""

        plain_document = plan_document([self.entry("cinza")], [trecho("cinza"), trecho("cinza", SEGMENT_S)])
        reference = (self.full_frame(plain_document, 0.2, "cinza"), self.full_frame(plain_document, 0.8, "cinza"))
        for intensity in (0, 0.5, 1):
            with self.subTest(intensity=intensity):
                document = plan_document(
                    [self.entry("cinza")],
                    [trecho("cinza"), trecho("cinza", SEGMENT_S, look={"path": "luts/invert.cube", "intensity": intensity})],
                )
                root = self.workdir(document, "cinza")
                render_preview(root)
                approve_workdir(root)
                render_full(root)
                before, looked = mp4_frame(root / "full.mp4", 0.2), mp4_frame(root / "full.mp4", 0.8)
                for index, (patch, center) in enumerate(zip(GRAYS, CENTERS, strict=True)):
                    self.assert_near(sample(before, center), tuple(float(v) for v in sample(reference[0], center)), 2)
                    original, inverted = patch[0], through(patch, invert)[0]
                    self.assert_near(sample(looked, center), (original + intensity * (inverted - original), 128, 128), 4)
                    if intensity == 0:
                        self.assert_near(sample(looked, center), tuple(float(v) for v in sample(reference[1], center)), 2)

    def test_a6_conversion_lut_runs_before_the_look(self) -> None:
        """A6: `input_lut` (metade) e look (inversão) no mesmo trecho dão inversão da metade, e não metade da inversão."""

        document = plan_document(
            [self.entry("cinza", input_lut="luts/halve.cube")],
            [trecho("cinza", look={"path": "luts/invert.cube"})],
        )
        frame = self.full_frame(document, 0.2, "cinza")
        for patch, center in zip(GRAYS, CENTERS, strict=True):
            self.assert_near(sample(frame, center), through(patch, halve, invert), 4)
            wrong_order = through(patch, invert, halve)
            self.assertGreater(abs(sample(frame, center)[0] - wrong_order[0]), 10, "a ordem inversa daria o mesmo resultado")

    def test_a13_review_full_frame_equals_the_full_graph_frame_in_any_window(self) -> None:
        """A13: com `input_lut` e look, o quadro da revisão `full` (inclusive em janela iniciada no meio) é o da full."""

        name = "cores10"
        document = plan_document(
            [self.entry(name, input_lut="luts/halve.cube")],
            [trecho(name), trecho(name, SEGMENT_S, look={"path": "luts/invert.cube", "intensity": 0.5})],
        )
        root = self.workdir(document, name)
        full = self.graph_frames(root)
        self.assertEqual(len(full), 30)
        for first, count in ((0, 30), (7, 5), (22, 6)):
            with self.subTest(first_frame=first):
                self.assertEqual(self.review_frames(root, first, count), full[first:first + count])


if __name__ == "__main__":
    unittest.main()
