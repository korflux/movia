"""Instância da interface por trabalho: `ui start`, `ui stop`, `ui clean` e o registro em `.tmp` (lado da CLI).

Responsabilidade: subir o servidor (`python -m editor.ui.server`) em segundo plano, reaproveitar uma
instância viva, encerrá-la com os FFmpeg filhos, manter o registro dela e limpar o cache da revisão com ela
parada. Este módulo não importa o servidor; do núcleo da revisão traz só a limpeza (`review.clean_review_cache`).

Registro (`.tmp/ui-instance.json`): pid, porta, token e identidade da instância, escrito pelo próprio
servidor depois de escutar e removido no encerramento. É arquivo regular do trabalho (sem links nem
pontos de reanálise), publicado por substituição atômica. O token nunca passa por argumento de
processo: o servidor o gera e só o registro o leva à CLI.

Instância "viva" não é pid vivo: é a porta registrada respondendo com a identidade registrada
(`INSTANCE_HEADER`) e o pid registrado (`PID_HEADER`). Isso trata processo morto como ausente e impede que
`stop` mate um pid reaproveitado pelo sistema, ou posto num registro forjado, para outro programa: só se
encerra o processo que a própria porta provou ser o da instância. Sem registro que leve a ela, a instância é achada pela
posse do servidor (mais abaixo) e passa pela mesma prova.

Trava de ciclo de vida (phase 9, passo 7): `ui start` e `ui clean` tomam, cada um pelo tempo da própria operação,
a mesma trava exclusiva (`.tmp/.ui-lifecycle.lock`, criada com `O_EXCL` e com o pid do dono). Duas chamadas de
`ui start` no mesmo trabalho não sobem dois servidores (a segunda espera e devolve `running`) e `ui clean` nunca
corre junto de um `ui start`. A trava de um dono morto (pid inexistente, ou arquivo sem pid e já antigo) é órfã e é
recuperada por quem a encontra; arquivo ainda sem pid e recém-criado é de um dono que está escrevendo e vale como ocupado.
`ui start` espera até `START_TIMEOUT_S + STOP_TIMEOUT_S` (a operação do dono pode levar tudo isso); `ui clean` não
espera e recusa com `UI_CLEAN_BUSY`. `ui stop` não toma a trava (encerrar sempre tem de funcionar).

Posse do servidor (phase 9, passo 7, A12; phase 10, passo 5b, E9): o servidor, ao se registrar (`write_instance`), cria e
mantém abertos, até o processo acabar, dois objetos nomeados do Windows no espaço de nomes `Local` (o da sessão de login),
ambos com o SHA-256 da identidade do diretório do trabalho (número de série do volume e índice do arquivo, que sobrevivem a
renomear a pasta dentro do volume): o mutex `PRESENCE_PREFIX` + hash e o mapeamento em memória de mesmo nome com o sufixo
`PRESENCE_DATA_SUFFIX` (os dois tipos dividem um espaço de nomes só, então o sufixo é obrigatório). O sistema destrói os dois
em qualquer morte, inclusive no `taskkill /F` do `stop`, e nenhum filho (FFmpeg) herda o identificador. São a prova de que o
servidor vive que não depende do registro nem de uma resposta HTTP:
- o mutex vale só por existir: `ui clean` recusa (`UI_CLEAN_RUNNING`) quando a instância responde pela porta OU quando a posse existe
  (`server_presence_held`, mutex ou mapeamento), então registro apagado, ilegível ou de porta errada, e servidor travado sem
  responder, não deixam a limpeza apagar com a interface aberta;
- o mapeamento guarda pid, porta e identidade da instância (`Presence`, sem o token), para `ui stop` e `ui start` acharem o
  servidor sem o registro. O que ele traz nunca basta para encerrar: o pid só é encerrado depois de `probe` na porta dele
  devolver a identidade e o pid do mapeamento. Com a posse mantida e sem essa prova (servidor que não responde, mapeamento
  ilegível ou pid alheio), `stop` e `start` recusam (`UI_STOP_FAILED` e `UI_START_FAILED`) sem encerrar nada, e `start` também
  não sobe um segundo servidor.
O recurso é um objeto do sistema, e não um arquivo, de propósito: qualquer identificador aberto dentro da pasta do trabalho a
impediria de ser renomeada com a interface aberta (contrato provado por
`test_start_without_a_plan_uses_the_current_folder_and_does_not_lock_it`).

ponytail: servidor com a posse mantida que não responde ao `probe` (travado, ou uma posse forjada por outro processo) não é
encerrado, e um servidor de versão anterior à 2.2.1 (só o mutex, sem o mapeamento) não pode ser achado sem o registro: nos dois
casos `ui stop` e `ui start` recusam sem tocar em nada; liberar à mão pelo pid ou esperar os 2 h de inatividade, e aceitar
encerrar por pid sem prova se esse travamento ocorrer de verdade.
Fora do Windows (macOS e Linux), a posse é um arquivo por trabalho, com o mesmo nome do mutex, na pasta privada do usuário
(`posix_lock_directory`, fora do trabalho): o servidor mantém `flock` exclusivo nele até morrer, e o mesmo arquivo carrega o
registro que no Windows vai no mapeamento. O kernel solta a trava em qualquer morte, inclusive no `SIGKILL` do `stop`, e o
descritor é `O_CLOEXEC`, então nenhum FFmpeg filho a herda.
ponytail: no Windows a posse vale dentro de uma sessão de login (espaço de nomes `Local`): com `ui clean`, `ui stop` ou
`ui start` rodados de outra sessão, só valem registro e sonda; usar o espaço de nomes `Global` se isso passar a ocorrer.
ponytail: a identidade do diretório muda se a pasta é movida para outro volume (copiar e apagar tem outro índice, e outro
volume, outro número de série): o servidor segue vivo com a posse do nome antigo, e a limpeza, o `stop` e o `start` pelo caminho
novo só confiam em registro e sonda; renomear ou mover dentro do mesmo volume é coberto. Volume que não fornece índice de arquivo (`st_ino` zero)
usa o caminho canônico no lugar, que não sobrevive a renomear, porque um nome comum a todos os trabalhos do volume faria
a limpeza de um recusar por causa do servidor de outro.
ponytail: a trava de ciclo de vida só cobre `ui start` e `ui clean`; um servidor iniciado direto por `python -m editor.ui.server`
não a toma (a posse do servidor ele toma, então o `ui clean` o respeita), e um pid reaproveitado por outro programa faz uma
trava órfã parecer viva até esse programa terminar (`ui start` desiste com `UI_START_FAILED` depois do prazo): registrar também
a hora de criação do dono se isso ocorrer de verdade.
ponytail: duas recuperações simultâneas da mesma trava órfã podem, com azar de microssegundos, deixar dois donos; o
mesmo efeito do estado anterior à trava, aceito até acontecer de verdade. O que sobra de uma recuperação interrompida
(`.ui-lifecycle.lock.<hex>.stale`) é varrido, pelo nome exato, na próxima vez que uma operação toma a trava.

Cache da revisão (phase 9): `ui stop` encerra o servidor e os FFmpeg filhos e remove o registro e os scripts de
filtro do render ao vivo, mas não toca em `.tmp/.review-cache`: janelas e proxies automáticos persistem para a
próxima abertura (o encerramento forçado só pode deixar `.part`, que o servidor novo apaga ao adotar o cache).
A limpeza do cache é o comando `ui clean` (`clean_ui`): recusa com a interface do trabalho viva (`UI_CLEAN_RUNNING`),
com a trava ocupada (`UI_CLEAN_BUSY`) e com o que não se prova próprio (`UI_CLEAN_UNSAFE` e `UI_CLEAN_NOT_OWNED`, sem
apagar nada); falha de E/S ao apagar é `UI_CLEAN_FAILED`. Nenhum desses códigos leva caminho na mensagem.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import webbrowser
from typing import Any

from ..contracts import EXIT_CODES, CliError, reject_duplicate_json_keys
from ..dependencies import is_regular_path, is_windows
from ..workdir import _ensure_directory, validate_workdir
from .limits import (
    HOST,
    INSTANCE_HEADER,
    LIVE_FILTER_PREFIX,
    PID_HEADER,
    PROBE_TIMEOUT_S,
    REGISTRY_NAME,
    START_TIMEOUT_S,
    STOP_TIMEOUT_S,
    TOKEN_PATTERN,
)
from .review import CacheCleanRefused, clean_review_cache


MAX_REGISTRY_BYTES = 4096
"""O registro tem poucas dezenas de bytes; um arquivo maior que isto não é nosso."""

_INSTANCE_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_REGISTRY_FIELDS = frozenset({"pid", "port", "token", "instance_id"})
_POLL_S = 0.05
_SERVER_MODULE = "editor.ui.server"

LIFECYCLE_LOCK_NAME = ".ui-lifecycle.lock"
"""Trava exclusiva de ciclo de vida, em `.tmp` do trabalho, que `ui start` e `ui clean` compartilham (lida por `capabilities`)."""
PRESENCE_PREFIX = "Local\\editor-ui-"
"""Prefixo do mutex nomeado que o servidor mantém enquanto vive (seguido de 32 hex do SHA-256 do trabalho), lido por `capabilities`."""
PRESENCE_HEX_CHARS = 32
PRESENCE_DATA_SUFFIX = "-data"
"""Sufixo do mapeamento nomeado que carrega pid, porta e identidade do servidor (mesmo nome do mutex mais este), lido por `capabilities`."""
_PRESENCE_MAGIC = b"EUI1"
_PRESENCE_RECORD = struct.Struct("<4sII16s")
"""Layout fixo do mapeamento (28 bytes, little-endian): marca e versão, pid, porta e os 16 bytes da identidade da instância."""
_ERROR_FILE_NOT_FOUND = 2
_ERROR_ALREADY_EXISTS = 183
_SYNCHRONIZE = 0x00100000
_PAGE_READWRITE = 0x04
_FILE_MAP_WRITE = 0x0002
_FILE_MAP_READ = 0x0004
_INVALID_HANDLE_VALUE = -1
LOCK_PARTIAL_GRACE_S = 2.0
"""Quanto tempo um arquivo de trava ainda sem pid legível vale como "o dono está escrevendo"; depois disso é órfão."""
_LOCK_TRANSIENT_S = 2.0
"""Quanto tempo um acesso negado ao criar a trava, sem arquivo à vista, vale como passageiro (o dono anterior ainda a apaga:
no Windows a exclusão pendente nega o acesso); acima disso `.tmp` não é gravável e a operação é recusada."""
_LOCK_MAX_BYTES = 32
_STALE_TOKEN_BYTES = 4
_STALE_LOCK_PATTERN = re.compile(rf"^{re.escape(LIFECYCLE_LOCK_NAME)}\.[0-9a-f]{{{2 * _STALE_TOKEN_BYTES}}}\.stale$")
"""Nome exato do que uma recuperação de trava interrompida deixa em `.tmp` (`_recover_orphan_lock`): só isto é varrido."""
_presence_handles: dict[str, int] = {}
"""Identificadores do mutex e do mapeamento da posse que ESTE processo (o servidor) mantém, por nome; vivem até o processo acabar."""

_CLEAN_ERRORS = {
    "UI_CLEAN_RUNNING": (
        "A interface deste trabalho está aberta. Rode `editor ui stop` e tente de novo; nada foi apagado.",
        EXIT_CODES["STATE"],
    ),
    "UI_CLEAN_BUSY": (
        "Outra operação da interface está em andamento neste trabalho. Tente de novo em instantes; nada foi apagado.",
        EXIT_CODES["OPERATION"],
    ),
    "UI_CLEAN_UNSAFE": (
        "O cache da revisão tem link, alias físico ou um arquivo que o plano usa como fonte. Nada foi apagado.",
        EXIT_CODES["STATE"],
    ),
    "UI_CLEAN_NOT_OWNED": (
        "O cache da revisão tem uma entrada que não se prova própria (marcador, inventário ou arquivo desconhecido). "
        "Nada foi apagado.",
        EXIT_CODES["STATE"],
    ),
    "UI_CLEAN_FAILED": (
        "Não foi possível apagar todo o cache da revisão. Rode o comando de novo.",
        EXIT_CODES["OPERATION"],
    ),
}
"""Erros públicos do `ui clean`: código estável, mensagem sem caminho e saída. Fonte de `CLEAN_ERROR_CODES` e do inventário."""
CLEAN_ERROR_CODES = tuple(_CLEAN_ERRORS)
_CLEAN_REASONS = {"unsafe": "UI_CLEAN_UNSAFE", "plans_unsafe": "UI_CLEAN_UNSAFE", "not_owned": "UI_CLEAN_NOT_OWNED",
                  "busy": "UI_CLEAN_BUSY"}
"""Motivo de `review.CacheCleanRefused` -> código público."""
_PLANS_UNSAFE_MESSAGE = "A pasta de planos do trabalho não é segura (link, componente irregular ou planos demais). Nada foi apagado."
"""Mensagem de `UI_CLEAN_UNSAFE` quando a causa é `plans/` (motivo `plans_unsafe`); sem caminho, como as demais."""


@dataclass(frozen=True)
class Instance:
    """Instância registrada: processo, porta, token da URL e identidade provada pelo `INSTANCE_HEADER`."""

    pid: int
    port: int
    token: str
    instance_id: str


@dataclass(frozen=True)
class Presence:
    """O que o mapeamento da posse traz de um servidor vivo: pid, porta e identidade, sem o token.

    Serve só para achar o servidor sem o registro. Não prova nada sozinho: `probe` precisa devolver esta identidade e este pid
    pela porta antes de qualquer encerramento.
    """

    pid: int
    port: int
    instance_id: str


def _error(code: str, message: str, exit_code: int) -> CliError:
    """Cria um erro público seguro para as falhas de abrir e encerrar a interface."""

    return CliError(code=code, message=message, exit_code=exit_code)


def _clean_error(code: str, message: str | None = None) -> CliError:
    """Erro público do `ui clean` pelo código estável (mensagem e saída de `_CLEAN_ERRORS`, salvo `message` mais específica)."""

    default_message, exit_code = _CLEAN_ERRORS[code]
    return CliError(code=code, message=message or default_message, exit_code=exit_code)


def _clean_refusal(refusal: CacheCleanRefused) -> CliError:
    """Traduz a recusa do núcleo da limpeza para o erro público, com a mensagem de `plans/` quando for essa a causa."""

    message = _PLANS_UNSAFE_MESSAGE if refusal.reason == "plans_unsafe" else None
    return _clean_error(_CLEAN_REASONS[refusal.reason], message)


def build_url(instance: Instance) -> str:
    """URL de entrada com o token, a única forma de abrir a sessão (o servidor tira o token do endereço)."""

    return f"http://{HOST}:{instance.port}/?token={instance.token}"


def registry_path(root: Path) -> Path:
    """Caminho do registro da instância dentro de `.tmp` do trabalho já validado."""

    return root / ".tmp" / REGISTRY_NAME


def _prepare_root(workdir: str | Path, *, create_tmp: bool) -> Path:
    """Valida o trabalho e, quando preciso, a pasta `.tmp`, sempre com o erro público `WORKDIR_INVALID`."""

    root = validate_workdir(workdir)
    if create_tmp:
        try:
            _ensure_directory(root / ".tmp")
        except CliError as error:
            raise _error(
                "WORKDIR_INVALID",
                "O diretório de trabalho não pode abrigar a interface com segurança.",
                EXIT_CODES["STATE"],
            ) from error
    return root


def _safe_registry(root: Path) -> Path | None:
    """Caminho do registro só se `.tmp` for pasta regular e o registro, arquivo regular; senão `None`.

    Pasta `.tmp` trocada por link ou junção nunca é lida nem alterada: o registro decide qual processo o
    `stop` encerra, então não pode vir de fora do trabalho.
    """

    path = registry_path(root)
    if is_regular_path(path.parent, directory=True) and is_regular_path(path):
        return path
    return None


def read_instance(root: Path) -> Instance | None:
    """Lê o registro; arquivo ausente, não regular, grande, malformado ou fora do formato vale como ausente."""

    path = _safe_registry(root)
    if path is None:
        return None
    try:
        if path.stat().st_size > MAX_REGISTRY_BYTES:
            return None
        payload = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicate_json_keys
        )
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(payload, dict) or set(payload) != _REGISTRY_FIELDS:
        return None
    pid, port, token, instance_id = (payload[key] for key in ("pid", "port", "token", "instance_id"))
    if (
        isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
        or isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536
        or not isinstance(token, str) or TOKEN_PATTERN.fullmatch(token) is None
        or not isinstance(instance_id, str) or _INSTANCE_ID_PATTERN.fullmatch(instance_id) is None
    ):
        return None
    return Instance(pid=pid, port=port, token=token, instance_id=instance_id)


def presence_name(root: Path) -> str:
    """Nome do mutex da posse do servidor deste trabalho: o prefixo e o SHA-256 da identidade do diretório.

    A identidade é `st_dev` e `st_ino` do diretório do trabalho (no Windows, o número de série do volume e o índice do
    arquivo): sobrevive a renomear a pasta dentro do volume, então a CLI chama o mesmo nome pelo caminho novo mesmo com o
    servidor, que partiu do caminho antigo, ainda vivo. O resumo evita que o nome revele a identidade ou o caminho. Sem índice
    de arquivo (`st_ino` zero) vale o caminho canônico (`realpath`, sem caixa). Levanta `OSError` se o diretório sumiu.
    """

    info = os.stat(root)
    if info.st_ino:
        identity = f"id:{info.st_dev}:{info.st_ino}"
    else:
        identity = "path:" + os.path.normcase(os.path.realpath(root))
    return PRESENCE_PREFIX + hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()[:PRESENCE_HEX_CHARS]


def _kernel32() -> Any:
    """`kernel32` com as assinaturas dos serviços de mutex e de mapeamento nomeado usados aqui (só no Windows)."""

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CreateFileMappingW.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    kernel32.CreateFileMappingW.restype = wintypes.HANDLE
    kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenFileMappingW.restype = wintypes.HANDLE
    kernel32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    kernel32.MapViewOfFile.restype = ctypes.c_void_p
    kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    kernel32.UnmapViewOfFile.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    # Trava do manifesto do cache (`review._manifest_lock`): o identificador é de 64 bits, então a assinatura é obrigatória.
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    return kernel32


def posix_lock_directory() -> Path:
    """Pasta privada do usuário que guarda a posse do servidor e as travas nomeadas fora do Windows.

    Equivale ao espaço de nomes `Local` do Windows: fica fora do trabalho (renomear a pasta do trabalho com a interface aberta
    continua possível) e é só do usuário. É `<tmp do sistema>/editor-ui-<uid>` (no macOS o tmp já é por usuário), criada com
    0700; se existir como link, com outro dono ou aberta a outros, levanta `OSError` em vez de confiar nela.
    """

    base = Path(tempfile.gettempdir()) / f"editor-ui-{os.getuid()}"
    try:
        os.mkdir(base, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(base)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("pasta de travas da interface não é privada do usuário")
    return base


def open_posix_lock_file(name: str, *, create: bool) -> int:
    """Abre o arquivo da trava nomeada `name` (nome de objeto do Windows, sem o prefixo de espaço de nomes) fora do Windows.

    Devolve o descritor (`O_CLOEXEC`: nenhum FFmpeg filho o herda, então a trava não sobrevive ao servidor), sem seguir link e só
    se for arquivo regular do usuário. `FileNotFoundError` quando não existe e `create` é falso; `OSError` nos demais casos.
    """

    path = posix_lock_directory() / (name.rsplit("\\", 1)[-1] + ".lock")
    flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    descriptor = os.open(path, flags, 0o600)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(descriptor)
        raise OSError("arquivo de trava da interface inválido")
    return descriptor


def _posix_lock_is_held(descriptor: int) -> bool:
    """Se outro descritor segura `flock` exclusivo no arquivo: tenta o compartilhado sem esperar e o solta se conseguiu."""

    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(descriptor, fcntl.LOCK_UN)
    return False


def presence_data_name(root: Path) -> str:
    """Nome do mapeamento que carrega pid, porta e identidade do servidor: o do mutex da posse mais `PRESENCE_DATA_SUFFIX`.

    O sufixo é obrigatório: mutex e mapeamento dividem o espaço de nomes dos objetos do sistema, e o segundo com o nome do
    primeiro falharia. Levanta `OSError` se o diretório sumiu.
    """

    return presence_name(root) + PRESENCE_DATA_SUFFIX


def _hold_presence(root: Path) -> None:
    """O servidor cria o mutex nomeado que prova que ele vive e o mantém aberto até o processo acabar.

    Só a existência do objeto importa (ninguém espera por ele). O identificador fica em memória, então só a morte do processo,
    ou `_release_presence`, o destrói. Se o objeto já existe (outro servidor do mesmo trabalho iniciado fora do `ui start`),
    este segue sem ele: o primeiro já basta para o `ui clean` recusar. Fora do Windows a posse é `flock` exclusivo no arquivo
    de mesmo nome em `posix_lock_directory`, que o kernel solta em qualquer morte do processo.
    """

    if not is_windows():
        _hold_posix_presence(root)
        return
    import ctypes

    try:
        name = presence_name(root)
    except OSError:
        return
    if name in _presence_handles:
        return
    kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return
    _presence_handles[name] = handle


def _create_mapping(name: str, record: bytes) -> int | None:
    """Cria o mapeamento nomeado em memória (sem arquivo: o lastro é o arquivo de paginação) com `record` e devolve o identificador.

    O conteúdo é escrito por uma visão que se desfaz na hora; o objeto persiste enquanto houver um identificador aberto, e o
    único que fica é o devolvido (não herdável, então nenhum FFmpeg filho o carrega). `None` se não criou ou se o nome já
    existe (outro servidor do trabalho, que segue dono dele: o conteúdo dele nunca é sobrescrito). Só no Windows.
    """

    import ctypes

    kernel32 = _kernel32()
    handle = kernel32.CreateFileMappingW(_INVALID_HANDLE_VALUE, None, _PAGE_READWRITE, 0, len(record), name)
    if not handle:
        return None
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    view = kernel32.MapViewOfFile(handle, _FILE_MAP_WRITE, 0, 0, len(record))
    if not view:
        kernel32.CloseHandle(handle)
        return None
    ctypes.memmove(view, record, len(record))
    kernel32.UnmapViewOfFile(view)
    return handle


def _hold_presence_data(root: Path, instance: Instance) -> None:
    """O servidor publica, no mapeamento nomeado, o pid, a porta e a identidade dele (sem o token) e o mantém até o processo acabar.

    É o que `ui stop` e `ui start` leem para achar o servidor vivo sem o registro (`read_presence`). Como o mutex, só a morte do
    processo, ou `_release_presence`, o destrói: nunca sobra o dado de um servidor morto. Fora do Windows o registro vai para o
    próprio arquivo da posse, e `read_presence` só o lê enquanto a trava está tomada.
    """

    if not is_windows():
        _write_posix_presence_data(root, instance)
        return
    try:
        name = presence_data_name(root)
    except OSError:
        return
    if name in _presence_handles:
        return
    record = _PRESENCE_RECORD.pack(
        _PRESENCE_MAGIC, instance.pid, instance.port, bytes.fromhex(instance.instance_id)
    )
    handle = _create_mapping(name, record)
    if handle is not None:
        _presence_handles[name] = handle


def _release_presence(root: Path) -> None:
    """Fecha o mutex e o mapeamento tomados por este processo (o servidor que sai); sem posse, não faz nada."""

    if not _presence_handles:
        return
    try:
        names = (presence_name(root), presence_data_name(root))
    except OSError:
        return
    if not is_windows():
        descriptors = {_presence_handles.pop(name) for name in names if name in _presence_handles}
        for descriptor in descriptors:
            os.close(descriptor)
        return
    for name in names:
        handle = _presence_handles.pop(name, None)
        if handle is not None:
            _kernel32().CloseHandle(handle)


def server_presence_held(root: Path) -> bool:
    """Existe um servidor vivo deste trabalho: o mutex ou o mapeamento da posse existe, mantido por este ou por outro processo.

    Tenta abrir os objetos existentes: abriu algum, há servidor; nenhum existe (`ERROR_FILE_NOT_FOUND` nos dois), não há. Qualquer
    outro erro (acesso negado a um objeto de outra conta, nome de outro tipo) e um diretório que não se consegue identificar
    não provam a ausência e valem como posse mantida. Fora do Windows, a posse é o `flock` exclusivo do arquivo da posse: arquivo
    ausente ou sem trava não é posse; qualquer outro erro vale como posse mantida, pelo mesmo motivo.
    """

    if not is_windows():
        try:
            descriptor = open_posix_lock_file(presence_name(root), create=False)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        try:
            return _posix_lock_is_held(descriptor)
        except OSError:
            return True
        finally:
            os.close(descriptor)
    import ctypes

    try:
        mutex, data = presence_name(root), presence_data_name(root)
    except OSError:
        return True
    kernel32 = _kernel32()
    for opener, access, name in (
        (kernel32.OpenMutexW, _SYNCHRONIZE, mutex),
        (kernel32.OpenFileMappingW, _FILE_MAP_READ, data),
    ):
        handle = opener(access, False, name)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        if ctypes.get_last_error() != _ERROR_FILE_NOT_FOUND:
            return True
    return False


def read_presence(root: Path) -> Presence | None:
    """Lê do mapeamento da posse o pid, a porta e a identidade do servidor vivo deste trabalho; sem mapeamento ou fora do formato, `None`.

    Abre o objeto só para leitura e o fecha em seguida. Nunca é prova: o mapeamento pode ser de outro programa ou estar
    corrompido, e quem o usa precisa de `probe` antes de agir. Marca, tamanho dos campos e faixa de pid e porta são conferidos;
    ausente e ilegível dão o mesmo `None`, e `server_presence_held` distingue os dois. Fora do Windows, lê o arquivo da posse
    só enquanto a trava dele está tomada: arquivo de servidor morto nunca é lido.
    """

    if not is_windows():
        return _read_posix_presence(root)
    try:
        name = presence_data_name(root)
    except OSError:
        return None
    kernel32 = _kernel32()
    handle = kernel32.OpenFileMappingW(_FILE_MAP_READ, False, name)
    if not handle:
        return None
    try:
        view = kernel32.MapViewOfFile(handle, _FILE_MAP_READ, 0, 0, _PRESENCE_RECORD.size)
        if not view:
            return None
        try:
            import ctypes

            raw = ctypes.string_at(view, _PRESENCE_RECORD.size)
        finally:
            kernel32.UnmapViewOfFile(view)
    finally:
        kernel32.CloseHandle(handle)
    magic, pid, port, identity = _PRESENCE_RECORD.unpack(raw)
    if magic != _PRESENCE_MAGIC or pid <= 0 or not 0 < port < 65536:
        return None
    return Presence(pid=pid, port=port, instance_id=identity.hex())


def _hold_posix_presence(root: Path) -> None:
    """Fora do Windows: o servidor toma `flock` exclusivo no arquivo da posse e mantém o descritor até o processo acabar."""

    import fcntl

    try:
        name = presence_name(root)
    except OSError:
        return
    if name in _presence_handles:
        return
    try:
        descriptor = open_posix_lock_file(name, create=True)
    except OSError:
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # Outro servidor do mesmo trabalho já é o dono: como no Windows, este segue sem a posse.
        os.close(descriptor)
        return
    _presence_handles[name] = descriptor


def _write_posix_presence_data(root: Path, instance: Instance) -> None:
    """Fora do Windows: grava pid, porta e identidade (sem token) no arquivo da posse que este processo segura."""

    try:
        name, data_name = presence_name(root), presence_data_name(root)
    except OSError:
        return
    descriptor = _presence_handles.get(name)
    if descriptor is None or data_name in _presence_handles:
        return
    record = _PRESENCE_RECORD.pack(_PRESENCE_MAGIC, instance.pid, instance.port, bytes.fromhex(instance.instance_id))
    try:
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, record, 0)
    except OSError:
        return
    _presence_handles[data_name] = descriptor


def _read_posix_presence(root: Path) -> Presence | None:
    """Fora do Windows: o registro do arquivo da posse, só se a trava está tomada por um servidor vivo."""

    try:
        descriptor = open_posix_lock_file(presence_name(root), create=False)
    except OSError:
        return None
    try:
        if not _posix_lock_is_held(descriptor):
            return None
        raw = os.pread(descriptor, _PRESENCE_RECORD.size, 0)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if len(raw) != _PRESENCE_RECORD.size:
        return None
    magic, pid, port, identity = _PRESENCE_RECORD.unpack(raw)
    if magic != _PRESENCE_MAGIC or pid <= 0 or not 0 < port < 65536:
        return None
    return Presence(pid=pid, port=port, instance_id=identity.hex())


def write_instance(root: Path, instance: Instance) -> None:
    """Registra o servidor: toma a posse (`_hold_presence`, o mutex, e `_hold_presence_data`, o mapeamento) e publica o registro por arquivo temporário e substituição atômica.

    Chamado pelo servidor depois de escutar. A posse vem antes do registro, então nunca há registro de servidor vivo sem ela.
    """

    path = registry_path(root)
    if not is_regular_path(path.parent, directory=True) or (
        os.path.lexists(path) and not is_regular_path(path)
    ):
        raise _error(
            "WORKDIR_INVALID",
            "O registro da interface não é um arquivo regular do trabalho.",
            EXIT_CODES["STATE"],
        )
    _hold_presence(root)
    _hold_presence_data(root, instance)
    payload = json.dumps(
        {"pid": instance.pid, "port": instance.port, "token": instance.token, "instance_id": instance.instance_id},
        separators=(",", ":"),
    ).encode("utf-8")
    descriptor, raw_temporary = tempfile.mkstemp(prefix=".ui-instance-", suffix=".tmp", dir=path.parent)
    temporary = Path(raw_temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def remove_instance(root: Path, instance_id: str | None = None) -> None:
    """Remove o registro; com `instance_id`, só se ele ainda for o desta instância (outra pode ter assumido).

    Com `instance_id` (a chamada do servidor ao sair) o processo também solta a posse que tomou em `write_instance`;
    a CLI chama sem ele e nunca a tem.
    """

    if instance_id is not None:
        _release_presence(root)
    path = _safe_registry(root)
    if path is None:
        return
    if instance_id is not None:
        current = read_instance(root)
        if current is None or current.instance_id != instance_id:
            return
    try:
        path.unlink()
    except OSError:
        pass


def probe(instance: Instance | Presence) -> bool:
    """Prova que a porta responde e é a instância dada (do registro ou do mapeamento da posse), sem autenticar nem criar sessão.

    O pedido sem cookie recebe 401 com a identidade no `INSTANCE_HEADER` e o pid no `PID_HEADER`; processo
    morto, porta de outro programa, identidade diferente ou pid diferente do dado resultam em `False`. Só `port`,
    `instance_id` e `pid` são usados, então o registro e o mapeamento passam pela mesma prova.
    """

    connection = http.client.HTTPConnection(HOST, instance.port, timeout=PROBE_TIMEOUT_S)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        response.read()
        identity = response.getheader(INSTANCE_HEADER, "")
        return (
            response.status == 401
            and hmac.compare_digest(identity.encode("utf-8", "replace"), instance.instance_id.encode("ascii"))
            and response.getheader(PID_HEADER) == str(instance.pid)
        )
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def terminate_tree(pid: int) -> None:
    """Encerra o processo do servidor e os FFmpeg filhos dele, à força.

    Windows: `taskkill /T /F` pelo caminho do sistema (sem depender do PATH). Fora dele, o servidor criado por `ui start`
    tem sessão própria e é líder do grupo, então o grupo inteiro recebe `SIGKILL`; um servidor iniciado direto por
    `python -m editor.ui.server` não é líder (o `killpg` falharia em silêncio), e aí a árvore é lida do `ps` e cada
    descendente, e por último o próprio processo, recebe `SIGKILL`.
    """

    if is_windows():
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run(
                [str(taskkill), "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
                shell=False,
                timeout=STOP_TIMEOUT_S,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        return
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
            return
    except OSError:
        return
    for victim in (*_posix_descendants(pid), pid):
        try:
            os.kill(victim, signal.SIGKILL)
        except OSError:
            pass


def _posix_descendants(pid: int) -> list[int]:
    """Descendentes de `pid` (filhos antes dos netos) pela tabela do `ps`, sem shell; tabela ilegível dá lista vazia."""

    try:
        result = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False,
                                shell=False, timeout=STOP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return []
    children: dict[int, list[int]] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
    found: list[int] = []
    pending = list(children.get(pid, []))
    while pending:
        current = pending.pop(0)
        if current not in found and current != pid:
            found.append(current)
            pending.extend(children.get(current, []))
    return found


def _remove_leftover_filter_scripts(root: Path) -> None:
    """Apaga de `.tmp` os scripts de filtro do render ao vivo que um servidor encerrado à força não removeu.

    Só arquivos regulares com o prefixo do render ao vivo: as prévias, a full e o resto de `.tmp` não são tocados.
    """

    try:
        entries = list((root / ".tmp").iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(LIVE_FILTER_PREFIX) and entry.suffix == ".txt" and is_regular_path(entry):
            try:
                entry.unlink()
            except OSError:
                pass


def _project_directory() -> Path:
    """Diretório estável para o servidor rodar: a raiz do pacote, nunca o trabalho nem a pasta do chamador.

    Um servidor com o trabalho como diretório atual impediria apagar a pasta (o Windows trava o
    diretório atual de um processo vivo). `dependencies` também procura `.tools` nesta raiz.
    """

    return Path(__file__).resolve().parents[3]


def _spawn_server(root: Path) -> subprocess.Popen[bytes]:
    """Inicia o servidor em segundo plano, sem herdar stdin, stdout nem stderr da CLI.

    O envelope de `ui start` precisa ser a única saída do stdout, e um filho que herdasse o pipe de um
    chamador que captura a saída o manteria aberto até o servidor morrer. No Windows o processo ganha
    grupo e console ocultos próprios e tenta sair do Job do chamador (um agente que encerra o Job ao
    fim do comando mataria o servidor); se o Job não permitir, repete sem sair dele.
    """

    command = [sys.executable, "-m", _SERVER_MODULE, "--workdir", str(root)]
    options: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": _project_directory(),
        "shell": False,
        "close_fds": True,
    }
    if not is_windows():
        return subprocess.Popen(command, start_new_session=True, **options)
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError:
        return subprocess.Popen(command, creationflags=flags, **options)


def _wait_until_ready(root: Path, process: subprocess.Popen[bytes]) -> Instance:
    """Espera o servidor recém-criado registrar-se e responder; falha com `UI_START_FAILED` se morrer ou demorar.

    O registro velho foi removido antes de criar o processo, então o primeiro registro que responde com a
    própria identidade é o do servidor criado agora. Não se compara o pid com o do `Popen`: no Windows o
    `python.exe` de um venv é um lançador que cria o interpretador real como filho, e o servidor registra o
    pid dele (o que o `stop` precisa encerrar).
    """

    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        instance = read_instance(root)
        if instance is not None and probe(instance):
            return instance
        time.sleep(_POLL_S)
    terminate_tree(process.pid)
    try:
        process.wait(timeout=STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        pass
    remove_instance(root)
    raise _error(
        "UI_START_FAILED",
        "A interface não ficou pronta no prazo.",
        EXIT_CODES["OPERATION"],
    )


def start_lock_wait_s() -> float:
    """Quanto `ui start` espera a trava de ciclo de vida: o tempo que a operação do dono pode levar (subir e, se falhar, encerrar)."""

    return START_TIMEOUT_S + STOP_TIMEOUT_S


def _pid_alive(pid: int) -> bool:
    """Se o processo `pid` existe, sem sinalizá-lo (no Windows `os.kill` o terminaria, então usa a API do sistema)."""

    if is_windows():
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # acesso negado: o processo existe
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _discard_quietly(path: Path) -> None:
    """Apaga o arquivo de trava (ou o que sobrou de uma recuperação) sem nunca levantar: a trava é só coordenação."""

    try:
        path.unlink()
    except OSError:
        pass


def _sweep_stale_locks(directory: Path) -> None:
    """Remove de `.tmp` o que uma recuperação de trava interrompida deixou (`.ui-lifecycle.lock.<hex>.stale`).

    Só pelo nome exato do padrão, e só arquivo regular com um único nome (`lstat`, sem seguir link nem mexer em alias
    físico, pasta ou outro arquivo parecido). Quem a chama já tem a trava, mas outra operação pode estar no meio de
    `_recover_orphan_lock` e usando uma destas sobras (ela a acabou de criar ao trocar o nome da trava órfã). Não há dano: se a
    sobra some, a conferência dela falha, ela não devolve nada ao lugar da trava, que já é nossa, e volta a esperar. O único
    caso ruim, uma trava viva trocada de nome por engano e varrida antes de ser devolvida, é o mesmo azar de microssegundos do
    ponytail de duas recuperações simultâneas do cabeçalho do módulo.
    """

    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if _STALE_LOCK_PATTERN.fullmatch(name) is None:
            continue
        candidate = directory / name
        try:
            if is_regular_path(candidate) and os.lstat(candidate).st_nlink == 1:
                os.unlink(candidate)
        except OSError:
            pass


def _recover_orphan_lock(path: Path) -> bool:
    """Tenta tomar uma trava existente de dono morto; devolve se ela saiu (quem chamou tenta criar de novo).

    Dono vivo (o pid existe, ou é este processo) ou arquivo ainda sem pid e recém-criado (o dono está escrevendo) vale como
    ocupado. Órfã (pid inexistente, ou sem pid legível e antiga) sai por troca de nome para um destino único e só é apagada
    depois de conferir que o que se trocou é o que se leu: se outro dono criou a trava entre a leitura e a troca, ela é
    devolvida ao lugar (quando ele ainda está livre) e a trava segue ocupada.
    """

    try:
        observed = path.read_bytes()[:_LOCK_MAX_BYTES]
        age = time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return True  # o dono liberou entre a tentativa de criar e a leitura
    except OSError:
        return False
    try:
        pid: int | None = int(observed.decode("ascii").strip())
    except ValueError:
        pid = None
    if pid is not None and pid > 0:
        if pid == os.getpid() or _pid_alive(pid):
            return False
    elif age < LOCK_PARTIAL_GRACE_S:
        return False
    stale = path.with_name(f"{path.name}.{secrets.token_hex(_STALE_TOKEN_BYTES)}.stale")
    try:
        os.rename(path, stale)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        moved = stale.read_bytes()[:_LOCK_MAX_BYTES]
    except OSError:
        moved = None
    if moved != observed:
        try:
            os.link(stale, path)
        except OSError:
            pass
        _discard_quietly(stale)
        return False
    _discard_quietly(stale)
    return True


@contextmanager
def lifecycle_lock(root: Path, *, wait_s: float, busy: CliError) -> Iterator[None]:
    """Trava exclusiva de ciclo de vida do trabalho, tomada por `ui start` e `ui clean` enquanto a operação durar.

    Cria `.tmp/.ui-lifecycle.lock` com `O_EXCL` e o pid do processo; quem não consegue espera até `wait_s` (0 não espera) e
    levanta `busy`, o erro público de quem chamou. Trava de dono morto é recuperada (`_recover_orphan_lock`). Ao sair só
    apaga o arquivo se ele ainda tem o pid deste processo, nunca a trava de outro. `.tmp` já foi validado por quem chama
    (pasta regular, sem link): a trava nunca é criada atrás de uma junction. Um caminho de trava que não é arquivo regular
    é recusado como trabalho inseguro, sem esperar. Acesso negado ao criar com o arquivo ausente é passageiro (o dono anterior
    ainda o apaga) até `_LOCK_TRANSIENT_S`, e só depois é recusa.
    """

    path = root / ".tmp" / LIFECYCLE_LOCK_NAME
    token = str(os.getpid()).encode("ascii")
    started = time.monotonic()
    deadline = started + wait_s
    unsafe = _error(
        "WORKDIR_INVALID",
        "O diretório de trabalho não pode abrigar a interface com segurança.",
        EXIT_CODES["STATE"],
    )
    while True:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except (FileExistsError, PermissionError) as error:
            try:
                os.lstat(path)
                present = True
            except OSError:
                present = False  # ausente, ou o dono anterior a apaga agora (Windows: exclusão pendente nega o acesso)
            if not present:
                if isinstance(error, PermissionError) and time.monotonic() - started > _LOCK_TRANSIENT_S:
                    raise unsafe from error  # a negação não passa: `.tmp` não é gravável
                time.sleep(_POLL_S)
                continue
            if not is_regular_path(path):
                if os.path.lexists(path):
                    raise unsafe from error  # existe e não é arquivo regular (pasta, link): não se segue
                time.sleep(_POLL_S)  # sumiu entre as duas conferências: o dono acabou de liberar
                continue
            if _recover_orphan_lock(path):
                continue
            if time.monotonic() >= deadline:
                raise busy from error
            time.sleep(_POLL_S)
            continue
        except OSError as error:
            raise unsafe from error
        try:
            os.write(descriptor, token)
        except OSError as error:
            os.close(descriptor)
            _discard_quietly(path)
            raise unsafe from error
        os.close(descriptor)
        break
    _sweep_stale_locks(path.parent)
    try:
        yield
    finally:
        try:
            if path.read_bytes()[:_LOCK_MAX_BYTES] == token:
                _discard_quietly(path)
        except OSError:
            pass


def _orphan_presence(root: Path, unproven: CliError) -> Presence | None:
    """O servidor vivo deste trabalho que o registro não alcança, já com a identidade provada; `None` se não há servidor.

    Quem chama já viu que o registro não leva a um servidor que responde (ausente, de processo morto, forjado ou de porta
    errada). Aqui a posse diz se mesmo assim há servidor: mapeamento legível cuja porta responde com a identidade e o pid dele
    (`probe`) é o servidor, devolvido para ser encerrado. Posse mantida sem essa prova (porta que não responde, mapeamento
    ilegível ou de outro programa, só o mutex de um servidor anterior à 2.2.1) levanta `unproven` sem tocar em nada: na dúvida
    recusa, nunca encerra um pid que o servidor da porta não confirmou. Sem posse, `None`: o processo que ocupe o pid antigo
    do registro é alheio e é deixado em paz.
    """

    presence = read_presence(root)
    if presence is not None:
        if probe(presence):
            return presence
        raise unproven
    if server_presence_held(root):
        raise unproven
    return None


def _terminate_and_wait(target: Instance | Presence, root: Path) -> bool:
    """Encerra a árvore do servidor `target` (já provado) e espera ele sumir: a porta deixa de responder e a posse é liberada.

    Esperar a posse importa porque o sistema fecha os identificadores do processo morto um instante depois do encerramento:
    um servidor novo que subisse nesse intervalo acharia o mutex ainda existente e seguiria sem a posse, e um `ui clean` logo
    depois do `stop` recusaria sem motivo. Devolve se sumiu dentro de `STOP_TIMEOUT_S`.
    """

    terminate_tree(target.pid)
    deadline = time.monotonic() + STOP_TIMEOUT_S
    while probe(target) or server_presence_held(root):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)
    return True


def start_ui(workdir: str | Path, *, open_browser: bool = True) -> dict[str, Any]:
    """`ui start`: reaproveita a instância viva ou sobe uma nova, e abre o navegador na URL com o token.

    Devolve `state` (`started` ou `running`), `url`, `pid` e `port`. Registro de instância morta é
    descartado antes de subir a nova. Sem registro que leve a um servidor que responde, mas com um servidor vivo do trabalho
    (registro apagado), `_orphan_presence` o acha pela posse: com a identidade provada ele é encerrado e sobe um novo
    (`started`, nunca um segundo servidor ao lado do órfão); sem a prova, `UI_START_FAILED` e nada é encerrado nem iniciado.
    Tudo até o servidor responder roda sob a trava de ciclo de vida: duas chamadas
    simultâneas sobem um servidor só (a segunda espera e devolve `running`) e `ui clean` não corre junto. Se a trava
    não liberar no prazo, `UI_START_FAILED`.
    """

    root = _prepare_root(workdir, create_tmp=True)
    busy = _error(
        "UI_START_FAILED",
        "Outra operação da interface está em andamento neste trabalho.",
        EXIT_CODES["OPERATION"],
    )
    with lifecycle_lock(root, wait_s=start_lock_wait_s(), busy=busy):
        instance = read_instance(root)
        state = "running"
        if instance is None or not probe(instance):
            orphan = _orphan_presence(
                root,
                _error(
                    "UI_START_FAILED",
                    "Há uma interface deste trabalho cuja identidade não foi possível provar; nada foi encerrado nem iniciado.",
                    EXIT_CODES["OPERATION"],
                ),
            )
            if orphan is not None and not _terminate_and_wait(orphan, root):
                raise _error(
                    "UI_START_FAILED",
                    "Não foi possível encerrar a interface anterior deste trabalho.",
                    EXIT_CODES["OPERATION"],
                )
            remove_instance(root)
            try:
                process = _spawn_server(root)
            except OSError as error:
                raise _error(
                    "UI_START_FAILED",
                    "Não foi possível iniciar a interface.",
                    EXIT_CODES["OPERATION"],
                ) from error
            instance = _wait_until_ready(root, process)
            state = "started"
    url = build_url(instance)
    if open_browser:
        webbrowser.open(url)
    return {"state": state, "url": url, "pid": instance.pid, "port": instance.port}


def stop_ui(workdir: str | Path) -> dict[str, Any]:
    """`ui stop`: encerra o servidor e os FFmpeg filhos da instância viva do trabalho.

    A instância é a registrada, quando a porta dela responde com a identidade e o pid do registro, ou, sem registro que
    leve a ela (apagado, ilegível, de processo morto ou forjado), a que a posse do servidor revela (`_orphan_presence`),
    com a mesma prova pela porta. Sem instância, ou com registro de processo morto e nenhuma posse, devolve `not_running`
    (e limpa o registro velho): um processo alheio que ocupe o pid antigo é deixado em paz. Posse mantida sem a identidade
    provada é `UI_STOP_FAILED` sem encerrar nada nem apagar o registro. O cache da revisão não é tocado (persiste entre aberturas).
    """

    root = _prepare_root(workdir, create_tmp=False)
    # O encerramento forçado não executa os blocos finally do servidor: scripts de filtro ficam em `.tmp` e são
    # removidos aqui; o cache da revisão fica, e o `.part` que o encerramento deixa é tratado na reabertura.
    instance: Instance | Presence | None = read_instance(root)
    if instance is None or not probe(instance):
        instance = _orphan_presence(
            root,
            _error(
                "UI_STOP_FAILED",
                "Há uma interface deste trabalho cuja identidade não foi possível provar; nada foi encerrado.",
                EXIT_CODES["OPERATION"],
            ),
        )
    if instance is None:
        remove_instance(root)
        _remove_leftover_filter_scripts(root)
        return {"state": "not_running"}
    if not _terminate_and_wait(instance, root):
        raise _error(
            "UI_STOP_FAILED",
            "Não foi possível encerrar a interface.",
            EXIT_CODES["OPERATION"],
        )
    remove_instance(root)
    _remove_leftover_filter_scripts(root)
    return {"state": "stopped"}


def clean_ui(workdir: str | Path) -> dict[str, Any]:
    """`ui clean`: apaga o conteúdo próprio de `.tmp/.review-cache` com a interface do trabalho parada.

    Devolve `state` (`cleaned`, ou `empty` quando não havia cache: idempotente) e o que saiu: `files` e `bytes` apagados e
    `preserved`, os arquivos em quarentena que ficaram (sem caminhos). Fonte, plano, aprovação, preview, full, `plans/` e
    `proxy/` nunca são tocados: o núcleo (`review.clean_review_cache`) só apaga o que prova ser derivado próprio dentro do
    cache e protege as fontes de todos os planos (a raiz e `plans/<nome>/`). `unreadable_plans` (caminhos relativos) entra no
    envelope só quando algum `plan.json` está ilegível; nesse caso o que não tem identidade provada é preservado.

    Ordem: valida o trabalho; `plans/` linkado ou com mais de 100 planos recusa (`UI_CLEAN_UNSAFE`) até sem cache; sem
    `.tmp` não há o que limpar (nada é criado); `.tmp` que não é pasta regular é recusado;
    toma a trava de ciclo de vida sem esperar (`UI_CLEAN_BUSY`); recusa com a interface do trabalho viva (`UI_CLEAN_RUNNING`)
    e só então limpa. Viva é: a instância registrada responde pela porta com a identidade e o pid do registro (a prova do
    `stop`), OU outro processo mantém a posse do servidor (`server_presence_held`), que independe do registro e da resposta.
    Recusas do núcleo viram `UI_CLEAN_UNSAFE`, `UI_CLEAN_NOT_OWNED` ou `UI_CLEAN_BUSY` (a trava do manifesto, tomada por
    `render full`/`render preview`, ficou ocupada além do prazo) e falha de E/S, `UI_CLEAN_FAILED`; nenhuma leva
    caminho nem o `PLAYBACK_FAILED` da reprodução.
    """

    root = _prepare_root(workdir, create_tmp=False)
    tmp = root / ".tmp"
    if not os.path.lexists(tmp):
        # Sem `.tmp` não há cache, mas `plans/` inseguro recusa do mesmo jeito (o núcleo lê `plans/` antes do cache).
        try:
            clean_review_cache(root)
        except CacheCleanRefused as refusal:
            raise _clean_refusal(refusal) from refusal
        return {"state": "empty", "files": 0, "bytes": 0, "preserved": 0}
    if not is_regular_path(tmp, directory=True):
        raise _clean_error("UI_CLEAN_UNSAFE")
    with lifecycle_lock(root, wait_s=0.0, busy=_clean_error("UI_CLEAN_BUSY")):
        instance = read_instance(root)
        if (instance is not None and probe(instance)) or server_presence_held(root):
            raise _clean_error("UI_CLEAN_RUNNING")
        try:
            report = clean_review_cache(root)
        except CacheCleanRefused as refusal:
            raise _clean_refusal(refusal) from refusal
        except OSError as error:
            raise _clean_error("UI_CLEAN_FAILED") from error
    if report is None:
        return {"state": "empty", "files": 0, "bytes": 0, "preserved": 0}
    return {"state": "cleaned", **report}
