"""Infraestrutura compartilhada pelos testes: limpeza confiável das pastas descartáveis `tmp-*` e a exigência
de dependências e fixtures (`require_tools`, `require_fixtures`, `require_dependency`), que falha o teste em vez de pulá-lo.

Módulo neutro e leve (só biblioteca padrão, nada executa na importação; `require_tools` importa
`editor.dependencies` só quando chamado) para que qualquer módulo de teste use o mesmo código sem importar outro
módulo de teste. A prova do comportamento está em `tests/test_support.py`.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import warnings


# --- Grafo anterior ao timestamp refeito no posicionamento do áudio (2.16.1) --------------------------

_POSITION_RETIMING = re.compile(r"(adelay=[0-9.]+\|[0-9.]+),asetpts=round\(N/SR/TB\)")


def without_position_retiming(filter_complex: str) -> str:
    """Texto do grafo como era até a 2.16.0: tira o `asetpts` que `_position_audio_group` põe logo depois do `adelay`.

    A 2.16.1 refaz o timestamp de todo grupo de áudio posicionado (correção do áudio inicial descartado), o que muda o
    texto de qualquer grafo com áudio depois de t=0. Os goldens que provam "sem o recurso X o grafo é o da versão Y"
    continuam valendo para todo o resto do grafo: eles comparam este texto, e
    `tests/test_audio_tracks_render.py` prova que as amostras do grafo novo e as deste texto são as mesmas.
    """

    return _POSITION_RETIMING.sub(lambda match: match.group(1), filter_complex)


# --- Grafo anterior à camada com posição exata de 1 pixel (2.17.0) ---------------------------------------

_LAYER_PAD = re.compile(
    r"(?P<crop>,crop=w=\d+:h=\d+:x=\(iw-ow\)/2:y=\(ih-oh\)/2)?"
    r",format=rgba,pad=w=max\(iw\\,(?P<width>\d+)\)\+(?P<dx>[01]):h=max\(ih\\,(?P<height>\d+)\)\+(?P<dy>[01]):"
    r"x=[^:]+:y=[^:]+:color=black@0\[(?P<label>media\d+)\];\[(?P<base>[^\]]+)\]\[(?P=label)\]overlay="
    r"x=(?P<x>\d+):y=(?P<y>\d+):"
)


def _legacy_layer(match: re.Match[str]) -> str:
    """Ramo da camada como até a 2.16: sem a borda transparente e com o x e o y do overlay da época."""

    left, top = int(match["x"]) + int(match["dx"]), int(match["y"]) + int(match["dy"])
    crop = match["crop"] or ""
    if crop:
        x, y = str(left), str(top)
    else:
        x, y = f"{left}+({match['width']}-w)/2", f"{top}+({match['height']}-h)/2"
    return f"{crop}[{match['label']}];[{match['base']}][{match['label']}]overlay=x={x}:y={y}:"


def without_layer_pad(filter_complex: str) -> str:
    """Texto do grafo como era até a 2.16: tira a borda transparente que `_media_layer_filter` põe na camada.

    A 2.17.0 põe a camada de imagem ou vídeo no pixel exato (borda transparente de `dx`/`dy` e overlay em posição par),
    o que muda o texto de todo plano com camada em `contain` ou em posição ímpar. Os goldens de versões anteriores comparam
    este texto; `tests/test_layer_position.py` prova a posição nova e `tests/test_preview_render.py` que os quadros fora da
    camada não mudam.
    """

    return _LAYER_PAD.sub(_legacy_layer, filter_complex)


# --- Grafo anterior ao posicionamento por `floor` da camada já aberta em T (2.24.0) --------------------------------

# Só o ramo da camada de mídia, que segue com `,format=rgba`; a camada de texto já usava `floor` e termina no rótulo.
_LAYER_FLOOR_PLACEMENT = re.compile(r"(setpts=PTS-STARTPTS\+)floor\(([^()]*/TB\)),")


def with_rounded_layer_placement(filter_complex: str) -> str:
    """Texto do grafo como era até a 2.23: a camada de vídeo já aberta em T posicionada com `round`, não com `floor`.

    A 2.24.0 arredonda para baixo o primeiro quadro dessa camada no render ao vivo (o `round` a deixava meio tique
    depois do quadro da montagem e o `overlay` não a aplicava no primeiro quadro). Só o stream e o quadro aberto no meio
    de uma camada mudam de texto; os grafos das janelas da revisão já usavam `floor` em outros pontos e não passam por
    aqui. Os goldens do stream de versões anteriores comparam este texto;
    `tests/test_timeline_frames.py::TimelineFrameWindowTests` prova a camada no primeiro quadro.
    """

    return _LAYER_FLOOR_PLACEMENT.sub(lambda match: f"{match.group(1)}round({match.group(2)},", filter_complex)


# --- Grafo anterior à grade de quadros do plano na full, na preview e no ao vivo (2.25.0) -------------------------

_FRAME_GRID_CHAIN = re.compile(
    r";\[v(\d+)\]setpts=PTS\+[^,;]+/TB,fps=fps=\d+/\d+:eof_action=pass,tpad=stop_mode=clone:stop=1,"
    r"trim=start_pts=\d+:end_pts=\d+,setpts=PTS-STARTPTS\[vgrid\1\]"
)
_GRID_LABEL = re.compile(r"\[vgrid(\d+)\]")
_BASE_PAD = re.compile(r",tpad=stop_mode=clone:stop=1(?=[^;]*\[v\d+base\])")
_BACKGROUND = re.compile(r"(color=c=black:s=\d+x\d+:r=([0-9.]+):d=)([0-9.]+)")


def _legacy_background(match: re.Match[str]) -> str:
    """Canvas preto de `motion`/`reframe` com a duração de antes da folga de 2 quadros (`BACKGROUND_SLACK_FRAMES`)."""

    duration = float(match.group(3)) - 2 / float(match.group(2))
    number = f"{duration:.6f}".rstrip("0").rstrip(".") or "0"
    return f"{match.group(1)}{number}"


def without_frame_grid(filter_complex: str) -> str:
    """Texto do grafo da full e da preview como era até a 2.24.0: sem a grade de quadros do plano.

    A 2.25.0 põe cada segmento nas vagas do plano (`ffmpeg_graph._frame_grid_chain`, que acrescenta a cadeia `vgrid{i}`
    depois de `v{i}` e o `concat` passa a ler `vgrid{i}`), o quadro clonado na base de `motion` e `reframe` e 2 quadros de
    folga no canvas preto deles. Só vale para grafos sem janela de tempo; os da revisão já tinham a grade. Os goldens de
    versões anteriores comparam este texto; `tests/test_full_grid.py` e `tests/test_full_chunks.py` provam a grade.
    """

    legacy = _FRAME_GRID_CHAIN.sub("", filter_complex)
    legacy = _GRID_LABEL.sub(lambda match: f"[v{match.group(1)}]", legacy)
    legacy = _BASE_PAD.sub("", legacy)
    return _BACKGROUND.sub(_legacy_background, legacy)


WORKFLOW_TEXT_WRAP = ("Para\nty", "Par\naty")
"""Quebra do texto "Paraty" do fixture `workflow` numa caixa de 320 px: pela largura real dos glifos (2.17.0) e pela
largura média de 0,6 em de antes. Em 320 px a palavra não cabe numa linha com nenhuma das regras."""


def with_average_width_wrap(filter_complex: str) -> str:
    """Texto do grafo do fixture `workflow` com a quebra de "Paraty" de antes da 2.17.0 (largura média).

    Os goldens de versões anteriores que congelam o grafo do `workflow` em 320 px comparam este texto: a quebra é a
    única diferença (provado em `tests/test_preview_render.py`, golden de 320), e a regra nova está em
    `tests/test_text_style.py`.
    """

    current, legacy = WORKFLOW_TEXT_WRAP
    return filter_complex.replace(current, legacy)


# --- Limpeza de pastas descartáveis ---------------------------------------------------------------

# Orçamento de espera da remoção: 25 x 0,2 s = até 5 s, gasto só quando a pasta resiste. No caminho
# normal a primeira tentativa remove tudo e nenhuma espera acontece.
REMOVE_TREE_ATTEMPTS = 25
REMOVE_TREE_WAIT_S = 0.2


def remove_tree(path: Path) -> None:
    """Remove a pasta descartável de teste e AVISA se ela sobrar; é a limpeza única dos testes que criam `tmp-*`.

    Causa raiz do lixo: no Windows o `rmdir` da pasta pode falhar por instantes mesmo com o conteúdo já
    apagado (um processo externo, como indexador, antivírus ou observador de arquivos, ainda a mantém
    aberta logo depois do render), e `shutil.rmtree(..., ignore_errors=True)` engole a falha e deixa uma
    pasta vazia na raiz do repositório. Aqui a remoção é repetida com espera curta, o que resolve o caso
    comum.

    Se a pasta ainda existir ao fim das tentativas, o resultado é um `ResourceWarning` e uma linha em
    `stderr` (a segunda sobrevive a um filtro de avisos) com o NOME da pasta, e a função retorna: pasta
    presa por um processo externo é sujeira inofensiva e não deve reprovar um teste de produto.
    """

    for _ in range(REMOVE_TREE_ATTEMPTS):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(REMOVE_TREE_WAIT_S)
    message = (
        f"pasta temporária de teste não removida após {REMOVE_TREE_ATTEMPTS} tentativas: {path.name} "
        "(provável processo externo com a pasta aberta; pode ser apagada à mão)"
    )
    warnings.warn(message, ResourceWarning, stacklevel=2)
    print(f"AVISO: {message}", file=sys.stderr)


# --- Dependências e fixtures exigidas ---------------------------------------------------------------

def _fail_missing(kind: str, names: list[str]) -> None:
    """Levanta a falha do teste nomeando o que falta; é o único texto de "ambiente incompleto" da suíte."""

    raise AssertionError(
        f"{kind} ausente: {', '.join(names)}. A suíte exige o ambiente completo e não pula o teste; "
        "instale ou restaure o item e rode de novo."
    )


def require_tools(*names: str) -> None:
    """Falha o teste (ou o `setUpClass`) nomeando o executável local que falta, resolvido como o editor o resolve.

    Causa raiz do pulo em silêncio: `SkipTest` por ferramenta ausente deixava a suíte terminar sem falha e sem a
    cobertura da aprovação, da full e da preview. Aqui a ausência é vermelho, com o nome do que falta. Só GPU
    ausente e plataforma errada podem pular (`unittest.skipUnless` com motivo explícito, nunca este caminho).
    """

    from editor import dependencies

    missing = [name for name in names if dependencies.resolve_executable(name) is None]
    if missing:
        _fail_missing("dependência", missing)


def require_fixtures(*paths: Path) -> None:
    """Falha o teste nomeando o fixture (arquivo ou pasta) que não existe, pelo nome do caminho dentro do repositório."""

    missing = [str(path) for path in paths if not path.exists()]
    if missing:
        _fail_missing("fixture", missing)


def remove_directory_link(link: Path | str) -> None:
    """Remove só o link criado por `make_directory_link`, nunca o alvo: `rmdir` na junction do Windows, `unlink` no symlink."""

    if sys.platform == "win32":
        os.rmdir(link)
    else:
        os.unlink(link)


def make_directory_link(link: Path, target: Path, *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    """Cria um link de diretório de prova: junction (`mklink /J`, sem privilégio) no Windows e symlink nos demais.

    Os dois são o mesmo ataque para o editor (componente que redireciona para fora do trabalho) e os dois são recusados
    pela mesma checagem (`is_regular_path`). Devolve o resultado como o `subprocess.run` que substitui (`returncode` 0 se
    criou); com `check`, falha como ele (`CalledProcessError`).
    """

    if sys.platform == "win32":
        return subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=check, capture_output=True)
    try:
        os.symlink(target, link, target_is_directory=True)
        returncode = 0
    except OSError:
        if check:
            raise
        returncode = 1
    return subprocess.CompletedProcess(["symlink", str(link), str(target)], returncode, b"", b"")


CHROME = Path({
    "win32": "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "darwin": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
}.get(sys.platform, "/usr/bin/google-chrome"))
"""Chrome que os E2E dirigem por CDP, na instalação padrão de cada sistema (o mesmo `DEFAULT_CHROME` de `tests/e2e/cdp.mjs`)."""


def require_dependency(found: object, name: str) -> None:
    """Falha o teste nomeando a dependência de host que a sondagem do chamador não achou (`pwsh`, `bash`, `node`, junção).

    Para o que `require_tools` não resolve: o chamador faz a sondagem própria (`shutil.which`, criação da junção) e
    passa o resultado; valor vazio ou `None` é ausência.
    """

    if not found:
        _fail_missing("dependência", [name])
