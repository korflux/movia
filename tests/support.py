"""Infraestrutura compartilhada pelos testes: limpeza confiável das pastas descartáveis `tmp-*` e a exigência
de dependências e fixtures (`require_tools`, `require_fixtures`, `require_dependency`), que falha o teste em vez de pulá-lo.

Módulo neutro e leve (só biblioteca padrão, nada executa na importação; `require_tools` importa
`editor.dependencies` só quando chamado) para que qualquer módulo de teste use o mesmo código sem importar outro
módulo de teste. A prova do comportamento está em `tests/test_support.py`.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import sys
import time
import warnings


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


def require_dependency(found: object, name: str) -> None:
    """Falha o teste nomeando a dependência de host que a sondagem do chamador não achou (`pwsh`, `bash`, `node`, junção).

    Para o que `require_tools` não resolve: o chamador faz a sondagem própria (`shutil.which`, criação da junção) e
    passa o resultado; valor vazio ou `None` é ausência.
    """

    if not found:
        _fail_missing("dependência", [name])
