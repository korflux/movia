"""Gera as capturas e o GIF do README (`docs/media/`) a partir da interface de revisão real.

Uso: `.venv\\Scripts\\python.exe -B scripts/readme_media.py [--out docs/media] [--chrome <caminho>]`

Fluxo: cria um trabalho de demonstração numa pasta temporária, com fontes sintéticas geradas pelo FFmpeg (nenhum
vídeo pessoal), um plano 16:9 na raiz e um plano `shorts` 9:16 em `plans/shorts/`; roda `init` e `plan validate`
pela CLI; sobe a interface com `ui start` (workdir absoluto), entrega a URL a `scripts/readme_media.mjs`, que dirige
o Chrome headless por CDP, e encerra com `ui stop` no mesmo trabalho, como manda a regra E4 do projeto. Por fim
monta o GIF com o FFmpeg (paleta própria, 960 px de largura) a partir dos quadros e das durações reais capturadas.

Decisões:
- Fontes sintéticas (gradientes, fractal e tons) para o README não depender de material de terceiros nem pessoal,
  e para qualquer pessoa conseguir regenerar as imagens com o mesmo resultado.
- Processos externos com argumentos estruturados, sem shell. A pasta temporária é apagada no fim, também em falha.
- Requisitos: FFmpeg no PATH (com `libmp3lame`), Node 24 e Chrome. Nada disto é dependência da CLI.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_SCRIPT = ROOT / "scripts" / "readme_media.mjs"
GIF_NAME = "demo-revisao.gif"
GIF_WIDTH = 960

# Fontes sintéticas: (arquivo, argumentos do FFmpeg depois de `-y`). Voz simulada com pausas a cada 6 s para a
# forma de onda e os cortes terem o que mostrar; b-rolls em 720p para o fractal não pesar.
SOURCES = (
    ("main.mp4", [
        "-f", "lavfi", "-i",
        "gradients=s=1920x1080:r=30:c0=0x0b1026:c1=0x3b2a8f:c2=0xff6a3d:c3=0x18c6b4:n=4:speed=0.012:type=radial:d=30",
        "-f", "lavfi", "-i",
        "aevalsrc='(0.55*sin(2*PI*140*t)+0.3*sin(2*PI*280*t)+0.15*sin(2*PI*420*t))*(0.5+0.5*sin(2*PI*4*t))"
        "*between(mod(t,6),0,4.6)*(0.6+0.4*sin(2*PI*0.37*t))':s=48000:d=30",
        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
    ]),
    ("broll-fractal.mp4", [
        "-f", "lavfi", "-i",
        "mandelbrot=s=1280x720:r=30:start_scale=1.0:end_scale=0.002:end_pts=340:maxiter=1000:outer=normalized_iteration_count",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-vf", "hue=h=150:s=0.8", "-t", "10", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "24", "-c:a", "aac",
    ]),
    ("broll-cor.mp4", [
        "-f", "lavfi", "-i",
        "gradients=s=1280x720:r=30:c0=0xffd166:c1=0xef476f:c2=0x118ab2:n=3:speed=0.03:type=linear:d=10",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20", "-c:a", "aac",
    ]),
    ("musica.mp3", [
        "-f", "lavfi", "-i",
        "aevalsrc='0.18*(sin(2*PI*220*t)+sin(2*PI*277.18*t)+sin(2*PI*329.63*t))*(0.6+0.4*sin(2*PI*0.5*t))':s=48000:d=20",
        "-c:a", "libmp3lame", "-b:a", "160k",
    ]),
)

SHADOW = {"offset_x_px": 4, "offset_y_px": 4, "blur_px": 6, "color": "#000000", "opacity": 0.5}


def keep(source_id: str, in_s: float, out_s: float) -> dict:
    """Áudio do próprio trecho, sem ganho: o padrão de um corte de fala."""

    return {"mode": "keep", "tracks": [{"source_id": source_id, "in_s": in_s, "out_s": out_s, "gain_db": 0}]}


def text(start_s: float, end_s: float, box: tuple[float, float, float, float], value: str, size_px: int, **extra) -> dict:
    """Camada de texto em Arial branca; `box` é (x, y, largura, altura) normalizados."""

    x, y, width, height = box
    return {"type": "text", "start_s": start_s, "end_s": end_s, "x": x, "y": y, "width": width, "height": height,
            "text": value, "font": "Arial", "size_px": size_px, "color": "#FFFFFF", "align": "left", "wrap": False, **extra}


SOURCE_LIST = [
    {"id": "fala", "kind": "video", "path": "sources/main.mp4"},
    {"id": "fractal", "kind": "video", "path": "sources/broll-fractal.mp4"},
    {"id": "cor", "kind": "video", "path": "sources/broll-cor.mp4"},
    {"id": "musica", "kind": "audio", "path": "sources/musica.mp3"},
]
AUDIO_PROCESSING = {
    "normalize_loudness": True, "target_lufs": -16, "limiter": {"enabled": True, "ceiling_dbfs": -1.5}, "ducking": False,
}

# Plano 16:9 da raiz: jump cuts na fala, dois b-rolls com a fala por baixo e música, punch-in por `reframe`,
# três letreiros (sombra e contorno) e vinheta leve.
MAIN_PLAN = {
    "schema_version": 2,
    "profile": {"aspect_ratio": "16:9", "vignette": 0.3},
    "sources": SOURCE_LIST,
    "segments": [
        {"video": {"source_id": "fala", "in_s": 0, "out_s": 4.4, "fit": "crop"}, "audio": keep("fala", 0, 4.4)},
        {"video": {"source_id": "fractal", "in_s": 0, "out_s": 3.6, "fit": "crop"},
         "audio": {"mode": "mix", "tracks": [
             {"source_id": "fala", "in_s": 6.0, "out_s": 9.6, "gain_db": 0},
             {"source_id": "musica", "in_s": 0, "out_s": 3.6, "gain_db": -14}]}},
        {"video": {"source_id": "fala", "in_s": 12.0, "out_s": 16.4, "fit": "crop",
                   "reframe": {"keyframes": [{"t_s": 0, "x": 0.5, "y": 0.5},
                                             {"t_s": 4.4, "x": 0.6, "y": 0.45, "zoom": 1.3}]}},
         "audio": keep("fala", 12.0, 16.4)},
        {"video": {"source_id": "cor", "in_s": 1.0, "out_s": 4.6, "fit": "crop"},
         "audio": {"mode": "mix", "tracks": [
             {"source_id": "fala", "in_s": 18.0, "out_s": 21.6, "gain_db": 0},
             {"source_id": "musica", "in_s": 4.0, "out_s": 7.6, "gain_db": -14}]}},
        {"video": {"source_id": "fala", "in_s": 24.0, "out_s": 28.4, "fit": "crop"}, "audio": keep("fala", 24.0, 28.4)},
    ],
    "cuts": [],
    "layers": [
        text(0.4, 4.2, (0.06, 0.72, 0.6, 0.16), "Dia 1 · Chegada", 84, shadow=SHADOW),
        text(8.6, 12.4, (0.06, 0.08, 0.5, 0.1), "Mirante da cidade", 56, shadow=SHADOW),
        text(16.8, 20.0, (0.2, 0.42, 0.6, 0.16), "Ingresso: 12 €", 96,
             outline={"width_px": 3, "color": "#1B1440"}) | {"align": "center"},
    ],
    "audio_processing": AUDIO_PROCESSING,
}

# Plano `shorts` 9:16 em `plans/shorts/`: o mesmo material recortado na vertical, com `reframe` acompanhando o centro.
SHORTS_PLAN = {
    "schema_version": 2,
    "profile": {"aspect_ratio": "9:16"},
    "sources": SOURCE_LIST,
    "segments": [
        {"video": {"source_id": "fala", "in_s": 0, "out_s": 4.4, "fit": "crop",
                   "reframe": {"keyframes": [{"t_s": 0, "x": 0.35, "y": 0.5}, {"t_s": 4.4, "x": 0.6, "y": 0.5}]}},
         "audio": keep("fala", 0, 4.4)},
        {"video": {"source_id": "fractal", "in_s": 0, "out_s": 3.6, "fit": "crop",
                   "reframe": {"keyframes": [{"t_s": 0, "x": 0.45, "y": 0.4}]}},
         "audio": {"mode": "mix", "tracks": [
             {"source_id": "fala", "in_s": 6.0, "out_s": 9.6, "gain_db": 0},
             {"source_id": "musica", "in_s": 0, "out_s": 3.6, "gain_db": -14}]}},
    ],
    "cuts": [],
    "layers": [text(0.3, 4.2, (0.08, 0.62, 0.84, 0.1), "Dia 1 · Chegada", 72, shadow=SHADOW) | {"align": "center"}],
    "audio_processing": AUDIO_PROCESSING,
}


def run(*arguments: str | Path, cwd: Path = ROOT) -> str:
    """Roda um processo com argumentos estruturados e devolve stdout; falha com a saída de erro dele."""

    result = subprocess.run([str(item) for item in arguments], cwd=cwd, capture_output=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        # O roteiro Node relata a falha em stdout (JSON) e o FFmpeg em stderr: as duas saídas entram na mensagem.
        detail = (result.stderr.strip() or result.stdout.strip())[-1500:]
        raise RuntimeError(f"{Path(str(arguments[0])).name} saiu com {result.returncode}: {detail}")
    return result.stdout


def editor(*arguments: str | Path) -> dict:
    """Chama a CLI do editor no mesmo Python e devolve `data` do envelope; em erro, levanta com o `error` do envelope."""

    result = subprocess.run(
        [sys.executable, "-B", "-m", "editor", *map(str, arguments), "--json"],
        cwd=ROOT, capture_output=True, encoding="utf-8", check=False,
    )
    envelope = json.loads(result.stdout or "{}")
    if not envelope.get("ok"):
        raise RuntimeError(f"editor {' '.join(map(str, arguments[:2]))}: {envelope.get('error')}")
    return envelope["data"]


def build_workdir(workdir: Path) -> None:
    """Gera as fontes sintéticas, grava os dois planos e valida cada um pela CLI."""

    sources = workdir / "sources"
    sources.mkdir(parents=True)
    for name, arguments in SOURCES:
        run("ffmpeg", "-v", "error", "-y", *arguments, sources / name)
    editor("init", "--workdir", workdir)
    (workdir / "plan.json").write_text(json.dumps(MAIN_PLAN, ensure_ascii=False, indent=2), encoding="utf-8")
    shorts = workdir / "plans" / "shorts"
    shorts.mkdir(parents=True)
    (shorts / "plan.json").write_text(json.dumps(SHORTS_PLAN, ensure_ascii=False, indent=2), encoding="utf-8")
    editor("plan", "validate", "--workdir", workdir)
    editor("plan", "validate", "--workdir", workdir, "--plan", "shorts")


def build_gif(frames: Path, target: Path) -> None:
    """Monta o GIF dos quadros com as durações reais, numa paleta própria e a `GIF_WIDTH` de largura."""

    graph = (f"fps=12,scale={GIF_WIDTH}:-1:flags=lanczos,split[a][b];"
             "[a]palettegen=max_colors=192:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle")
    run("ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", frames / "quadros.txt",
        "-filter_complex", graph, "-loop", "0", target)


def main() -> int:
    """Gera tudo em `--out`; devolve 0 com as imagens publicadas e 1 em falha, sempre encerrando a interface."""

    parser = argparse.ArgumentParser(description="Gera as capturas e o GIF do README pela interface de revisão real.")
    parser.add_argument("--out", type=Path, default=ROOT / "docs" / "media")
    parser.add_argument("--chrome", default=None)
    options = parser.parse_args()
    out = options.out.resolve()
    out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="movia-readme-") as temporary:
        # O nome da pasta aparece no topo da interface, então ela tem nome de trabalho, não de pasta temporária.
        workdir = Path(temporary).resolve() / "vlog-dia-1"
        captures = Path(temporary).resolve() / "capturas"
        build_workdir(workdir)
        started = editor("ui", "start", "--workdir", workdir, "--no-open")
        try:
            command = ["node", CAPTURE_SCRIPT, "--url", started["url"], "--out", captures]
            if options.chrome:
                command += ["--chrome", options.chrome]
            report = json.loads(run(*command))
            if not report.get("ok"):
                raise RuntimeError(f"captura: {report.get('error')}")
        finally:
            editor("ui", "stop", "--workdir", workdir)
        for name in report["shots"]:
            shutil.copy2(captures / f"{name}.png", out / f"{name}.png")
        build_gif(captures / "gif", out / GIF_NAME)
    print(f"{len(report['shots'])} capturas e {GIF_NAME} ({report['frames']} quadros) em {out}")
    # Recuperações e mensagens do console ficam visíveis para quem gera: podem indicar defeito da interface.
    for step in report["retries"]:
        print(f"aviso: o player precisou de 'Tentar de novo' em {step}", file=sys.stderr)
    for message in report["console"]:
        print(f"console: {message}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
