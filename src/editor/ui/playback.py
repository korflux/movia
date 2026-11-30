"""Processos FFmpeg da interface: abertura, relé do stream, quadro de scrub e encerramento.

Responsabilidade: tudo o que o servidor faz com um FFmpeg depois que o núcleo ao vivo
(`editor.render.live`, T1) montou os argumentos. Aqui não há HTTP nem regra de montagem: o
chamador entrega os argumentos, uma função para escrever no cliente e o espaço (`ProcessSlots`) da
sessão em que o processo vive.

Garantias (spec, Contratos e Boundaries):
- sem shell e com argumentos estruturados (`spawn_ffmpeg`), sem janela de console no Windows;
- no máximo três processos por sessão, reservados antes da criação; nos tipos legados, um pedido
  novo do mesmo tipo e do mesmo plano encerra o anterior (a vaga é do tipo e do plano exibido pela página, `slot_kind`);
  páginas do mesmo navegador em planos diferentes não se derrubam, e o teto de três vale para a soma delas;
- sem vaga, `ProcessSlots.start` levanta `SlotsBusy` (o mesmo erro público dos tipos legados, que seguem
  recusando na hora); quem sabe esperar (a revisão: janela, áudio e proxy) lê a `version` do erro e dorme em
  `wait_change` até alguma vaga mudar, sem erro para o navegador. O cursor (`secondary=False`) recolhe um
  processo secundário e o marca (`was_preempted`), para o dono voltar à fila em vez de falhar;
- prioridade de processo (phase 9, decisão 8): no Windows o FFmpeg secundário (pré-carga da revisão) roda com
  prioridade abaixo do normal e o do cursor com a normal; `promote` (um job de fundo adotado pelo cursor) devolve a
  prioridade normal e `demote` a baixa de novo, então a pré-carga do episódio inteiro não disputa CPU com o que
  está sendo visto (`set_background_priority`);
- no stream legado, a pressão do pipe limita o FFmpeg ao ritmo do cliente, e um cliente parado por mais de
  `STREAM_STALL_TIMEOUT_S` (a escrita no socket estoura o prazo) ou desconectado encerra o processo;
- falha antes do primeiro byte vira `PLAYBACK_FAILED` e `FRAME_FAILED`; depois do primeiro byte o
  chamador só encerra a conexão (o cabeçalho de sucesso já saiu).

`relay_stream` serve aos dois streams: o da montagem (tipo `stream`) e o da fonte inteira do modo Fonte (tipo
`source`); `capture_frame`, ao quadro de scrub dos dois modos (tipo `frame`).

"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import subprocess
import re
import threading
import weakref

from .. import dependencies
from ..contracts import EXIT_CODES, CliError
from ..render import live
from ..workdir import validate_plan_name
from .limits import (
    MAX_PROCESSES_PER_SESSION,
    PROCESS_KINDS,
    STREAM_CHUNK_BYTES,
    STREAM_FIRST_BYTE_TIMEOUT_S,
)


def playback_failed() -> CliError:
    """Erro público de reprodução (F3), sem comando, stderr nem caminho na mensagem."""

    return CliError(
        code="PLAYBACK_FAILED",
        message="Não foi possível reproduzir este trecho.",
        exit_code=EXIT_CODES["OPERATION"],
    )


def frame_failed() -> CliError:
    """Erro público do quadro de scrub (F4), com a mesma mensagem do núcleo da T1."""

    return CliError(
        code="FRAME_FAILED",
        message="Não foi possível extrair este quadro.",
        exit_code=EXIT_CODES["OPERATION"],
    )


@dataclass
class SlotsBusy(CliError):
    """Sem vaga de FFmpeg agora: o erro público de `playback_failed`, distinguível por quem sabe esperar.

    Subclasse de `CliError` com o mesmo código e a mesma mensagem, então todo chamador que só trata
    `CliError` (os tipos legados, que recusam o pedido) segue igual. `version` é o contador de mudanças de
    vaga lido sob a trava no momento da recusa: `ProcessSlots.wait_change(version, ...)` volta assim que
    qualquer vaga mudar depois dele, sem perder uma liberação ocorrida entre a recusa e a espera.
    """

    version: int = 0


def review_audio_kind(token: str) -> str:
    """Tipo de vaga do áudio da revisão de um vínculo: um por vínculo (`replace` troca o encoder do pedido anterior).

    Ponto único do nome, usado por quem abre, cancela e confere o encoder do áudio; `ProcessSlots.start` o valida pelo mesmo padrão.
    """

    return "review-audio-" + token


def slots_busy(version: int) -> SlotsBusy:
    """Recusa por falta de vaga, com a mesma resposta pública de `playback_failed` e a versão da espera."""

    return SlotsBusy(
        code="PLAYBACK_FAILED",
        message="Não foi possível reproduzir este trecho.",
        exit_code=EXIT_CODES["OPERATION"],
        version=version,
    )


def slot_kind(base: str, plan: str | None) -> str:
    """Nome da vaga legada (`stream`, `source` ou `frame`) de uma página: `base` na raiz, `base:<plano>` num plano de `plans/`.

    O navegador é uma só sessão (o cookie) e as abas dele a dividem, então a vaga precisa distinguir as páginas por algo que
    o pedido já traz: o plano exibido. Duas páginas em planos diferentes ocupam vagas diferentes e não se derrubam; o teto
    de `MAX_PROCESSES_PER_SESSION` continua valendo para a soma delas. O nome do plano já vem validado pelo servidor.

    ponytail: duas páginas do mesmo navegador no MESMO plano ainda dividem a vaga (um pedido novo encerra o anterior, como
    na 2.3.0), porque os pedidos legados não carregam o vínculo da página; passar o vínculo nesses pedidos se duas abas no
    mesmo plano precisarem tocar juntas.
    """

    return base if plan is None else f"{base}:{plan}"


def _is_page_kind(kind: str) -> bool:
    """O nome é uma vaga legada válida: `stream`, `source` ou `frame`, com ou sem `:<plano>` de nome válido (nunca texto livre)."""

    base, separator, plan = kind.partition(":")
    if base not in PROCESS_KINDS:
        return False
    if not separator:
        return True
    try:
        validate_plan_name(plan)
    except CliError:
        return False
    return True


BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020
"""Classes de prioridade do Windows (`SetPriorityClass`): a do preparo de fundo e a do cursor."""


def set_background_priority(process: subprocess.Popen[bytes], *, background: bool) -> bool:
    """Põe o FFmpeg na prioridade abaixo do normal (fundo) ou na normal (cursor), só no Windows e sem nunca falhar.

    Devolve se a prioridade foi mudada. É aplicada depois da criação do processo (a assinatura de `spawn_ffmpeg`
    não muda) e pelo identificador que o próprio `Popen` guarda, então nunca atinge outro processo por reuso de pid;
    processo já encerrado, objeto sem identificador (um teste) ou outra plataforma deixam tudo como está: a prioridade
    é só um favor ao cursor, e o cursor também recolhe processo de fundo quando falta vaga.

    ponytail: só o Windows tem esta prioridade; em outras plataformas o fundo roda com a prioridade do servidor (baixar
    com `os.setpriority` é possível, mas subir de volta ao promover exige privilégio), tratar se a revisão passar a
    rodar fora do Windows.
    """

    handle = getattr(process, "_handle", None)
    if not dependencies.is_windows() or handle is None or process.poll() is not None:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetPriorityClass.restype = wintypes.BOOL
        return bool(kernel32.SetPriorityClass(int(handle), BELOW_NORMAL_PRIORITY_CLASS if background
                                              else NORMAL_PRIORITY_CLASS))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def kill_process(process: subprocess.Popen[bytes]) -> None:
    """Mata o processo sem esperar nem fechar o pipe, seguro de qualquer thread.

    O dono do processo (a thread que o leu) fecha e espera em `finalize_process`; fechar o pipe de
    outra thread enquanto ela lê não é seguro.
    """

    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


def finalize_process(process: subprocess.Popen[bytes]) -> None:
    """Encerra o processo e libera o pipe: usado só pela thread dona, no fim do pedido."""

    kill_process(process)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    if process.stdout is not None:
        try:
            process.stdout.close()
        except OSError:
            pass


class ProcessSlots:
    """Até três FFmpeg por cookie, incluindo jobs de revisão e os três tipos legados (cada um por plano exibido, `slot_kind`).

    Prioridade: o processo `secondary` (preparo de fundo da revisão) nunca toma a vaga de quem não é
    secundário, e o cursor (`secondary=False`), com as três vagas cheias, recolhe um secundário em vez de
    falhar. Um job que perdeu o último interessado (`demote`) vira secundário e, depois de `cancel`, é o
    primeiro a ser recolhido (o secundário já encerrado tem preferência sobre um ainda vivo). Toda mudança
    de vaga (`release`, `cancel`, `demote`, `terminate_all`, `notify`) incrementa `version` e acorda quem
    espera em `wait_change`.

    Prioridade de processo (phase 9, decisão 8): o processo secundário nasce com prioridade abaixo do normal e o do cursor
    com a normal (`set_background_priority`); `promote` e `demote` mudam a prioridade do processo vivo junto com a classe.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._version = 0
        self._by_kind: dict[str, subprocess.Popen[bytes]] = {}
        self._secondary: set[str] = set()
        self._preempted: weakref.WeakSet[subprocess.Popen[bytes]] = weakref.WeakSet()
        self._abandoned: weakref.WeakSet[subprocess.Popen[bytes]] = weakref.WeakSet()
        self._closed = False

    @property
    def version(self) -> int:
        """Contador de mudanças de vaga, para `wait_change` (ler um inteiro é atômico)."""

        return self._version

    def _bump(self) -> None:
        """Registra uma mudança de vaga e acorda quem espera; chamar com a trava adquirida."""

        self._version += 1
        self._changed.notify_all()

    def notify(self) -> None:
        """Acorda quem espera sem mudar nenhuma vaga (o estado de espera de alguém mudou)."""

        with self._lock:
            self._bump()

    def wait_change(self, version: int, timeout: float) -> None:
        """Dorme até a versão mudar, o conjunto ser encerrado ou o prazo passar, sem segurar a trava."""

        with self._lock:
            self._changed.wait_for(lambda: self._version != version or self._closed, timeout)

    def was_preempted(self, process: subprocess.Popen[bytes]) -> bool:
        """O processo foi recolhido pelo cursor (e não substituído, cancelado nem falhou por conta própria)."""

        with self._lock:
            return process in self._preempted

    def was_abandoned(self, process: subprocess.Popen[bytes]) -> bool:
        """O processo foi encerrado por `cancel(..., abandoned=True)`: ninguém mais queria o trabalho, ele não falhou."""

        with self._lock:
            return process in self._abandoned

    def holds(self, kind: str, process: subprocess.Popen[bytes]) -> bool:
        """`process` ainda é o registrado para o tipo (falso quando um pedido mais novo o substituiu ou ele foi liberado)."""

        with self._lock:
            return self._by_kind.get(kind) is process

    def start(self, kind: str, arguments: Sequence[str], *, stderr_pipe: bool = False,
              replace: bool = False, secondary: bool = False) -> subprocess.Popen[bytes]:
        """Reserva e cria sob a mesma trava, sem ultrapassar o teto mesmo durante substituição.

        Sem vaga (e sem secundário a recolher) levanta `SlotsBusy`; duplicidade de tipo, sessão encerrada e
        tipo inválido seguem como antes e nunca viram espera.
        """

        if (not _is_page_kind(kind) and re.fullmatch(r"review-video-[0-9a-f]{64}", kind) is None
            and re.fullmatch(r"review-audio-[A-Za-z0-9_-]{1,128}", kind) is None
            and re.fullmatch(r"review-proxy-[0-9a-f]{64}", kind) is None
            and re.fullmatch(r"review-gain-[0-9a-f]{64}", kind) is None):
            raise ValueError(kind)
        with self._lock:
            if self._closed:
                raise playback_failed()
            previous = self._by_kind.get(kind)
            if previous is not None and replace:
                kill_process(previous)
                try:
                    previous.wait(timeout=5)
                except subprocess.TimeoutExpired as error:
                    raise playback_failed() from error
                del self._by_kind[kind]
                self._secondary.discard(kind)
            elif previous is not None:
                raise playback_failed()
            if len(self._by_kind) >= MAX_PROCESSES_PER_SESSION:
                if secondary or not self._secondary:
                    raise slots_busy(self._version)
                # Um secundário que já encerrou (cancelado ou abandonado, vaga ainda não devolvida) sai primeiro:
                # custa nada e poupa um preparo de fundo que ainda está vivo.
                victim = next((name for name in self._secondary if self._by_kind[name].poll() is not None),
                              next(iter(self._secondary)))
                previous = self._by_kind[victim]
                self._preempted.add(previous)
                kill_process(previous)
                try:
                    previous.wait(timeout=5)
                except subprocess.TimeoutExpired as error:
                    raise playback_failed() from error
                del self._by_kind[victim]
                self._secondary.discard(victim)
            process = spawn_ffmpeg(arguments, stderr_pipe=stderr_pipe) if stderr_pipe else spawn_ffmpeg(arguments)
            self._by_kind[kind] = process
            if secondary:
                self._secondary.add(kind)
                set_background_priority(process, background=True)
            return process

    def promote(self, kind: str) -> None:
        """Um job adotado pelo cursor deixa de ser candidato à preempção e volta à prioridade normal (decisão 8)."""
        with self._lock:
            was_secondary = kind in self._secondary
            self._secondary.discard(kind)
            process = self._by_kind.get(kind)
            if was_secondary and process is not None:
                set_background_priority(process, background=False)

    def demote(self, kind: str) -> None:
        """Torna secundário o job que perdeu o último consumidor do cursor, com a prioridade abaixo do normal."""
        with self._lock:
            process = self._by_kind.get(kind)
            if process is not None:
                if kind not in self._secondary:
                    set_background_priority(process, background=True)
                self._secondary.add(kind)
                self._bump()

    def release(self, kind: str, process: subprocess.Popen[bytes]) -> None:
        """Libera o tipo, mas só se o processo ainda for o registrado (um mais novo pode tê-lo substituído)."""

        with self._lock:
            if self._by_kind.get(kind) is process:
                del self._by_kind[kind]
                self._secondary.discard(kind)
                self._bump()

    def cancel(self, kind: str, *, abandoned: bool = False) -> None:
        """Cancela um trabalho sem liberar sua vaga até o processo realmente encerrar.

        `abandoned=True` marca o processo morto porque o último interessado saiu (pedido ou página que se foi), na
        origem da morte e como `_preempted` faz com a preempção: o dono classifica a saída por essa marca (`was_abandoned`),
        não por quem pede a janela depois, e um abandono nunca conta como falha do FFmpeg.

        Também acorda quem espera, mesmo sem processo registrado: um job ainda na fila de vaga precisa
        reconferir se alguém o quer.
        """
        with self._lock:
            process = self._by_kind.get(kind)
            if process is not None:
                if abandoned:
                    self._abandoned.add(process)
                kill_process(process)
            self._bump()

    def terminate_all(self) -> None:
        """Mata todos os processos da sessão (sessão descartada ou servidor encerrando)."""

        with self._lock:
            self._closed = True
            processes = list(self._by_kind.values())
            self._by_kind.clear()
            self._secondary.clear()
            self._bump()
        for process in processes:
            kill_process(process)


def spawn_ffmpeg(arguments: Sequence[str], *, stderr_pipe: bool = False) -> subprocess.Popen[bytes]:
    """Abre o FFmpeg local com stdout em pipe e sem shell nem stdin.

    `CREATE_NO_WINDOW` evita que cada FFmpeg abra um console quando o servidor roda sem console.
    O stderr é descartado, salvo para o framecrc do áudio de revisão, que o chamador deve drenar.
    """

    executable = dependencies.resolve_executable("ffmpeg")
    if executable is None:
        raise CliError(
            code="DEPENDENCY_MISSING",
            message="FFmpeg não está disponível localmente.",
            exit_code=EXIT_CODES["DEPENDENCY"],
        )
    return subprocess.Popen(
        [str(executable), *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if stderr_pipe else subprocess.DEVNULL,
        shell=False,
        creationflags=subprocess.CREATE_NO_WINDOW if dependencies.is_windows() else 0,
    )


def _first_chunk(process: subprocess.Popen[bytes], timeout_s: float) -> bytes:
    """Lê o primeiro trecho do stream sob um relógio; sem byte no prazo o FFmpeg é morto.

    Vazio significa que o processo terminou (falha ou superado por outro pedido) ou estourou o prazo.
    """

    assert process.stdout is not None
    timer = threading.Timer(timeout_s, kill_process, args=(process,))
    timer.daemon = True
    timer.start()
    try:
        return process.stdout.read1(STREAM_CHUNK_BYTES)
    except (OSError, ValueError):
        return b""
    finally:
        timer.cancel()


def relay_stream(
    slots: ProcessSlots,
    kind: str,
    process: subprocess.Popen[bytes],
    *,
    send_headers: Callable[[], None],
    write: Callable[[bytes], None],
    touch: Callable[[], None],
    first_byte_timeout_s: float = STREAM_FIRST_BYTE_TIMEOUT_S,
) -> None:
    """Repassa o stdout do FFmpeg ao cliente até o fim do stream, sem nunca deixar o processo para trás.

    `send_headers` só é chamada depois do primeiro byte: antes disso uma falha ainda pode virar a
    resposta `PLAYBACK_FAILED`. `write` levanta `OSError` quando o cliente fecha a conexão ou deixa de
    consumir por mais que o prazo do socket; o erro sobe depois da limpeza. `touch` marca atividade
    para o prazo de inatividade do servidor.
    """

    try:
        first = _first_chunk(process, first_byte_timeout_s)
        if not first:
            raise playback_failed()
        send_headers()
        write(first)
        touch()
        assert process.stdout is not None
        while True:
            chunk = process.stdout.read1(STREAM_CHUNK_BYTES)
            if not chunk:
                return
            write(chunk)
            touch()
    finally:
        finalize_process(process)
        slots.release(kind, process)


def capture_frame(slots: ProcessSlots, arguments: Sequence[str], kind: str = "frame") -> bytes:
    """Roda o FFmpeg do quadro de scrub e devolve o JPEG, na vaga `kind` da sessão (`frame`, ou `frame:<plano>`).

    Mesmos argumentos e mesma conferência do `live.extract_frame` da T1, mas com o processo sob
    controle da sessão: um scrub novo mata o anterior (durante o arraste só o último é atendido).
    ponytail: duplica as poucas linhas de `live.extract_frame` porque ele não expõe o processo, extrair
    um `run_frame(process_hook)` em `live.py` quando esse módulo puder ser tocado.
    """

    try:
        process = slots.start(kind, arguments, replace=True)
    except OSError as error:
        raise frame_failed() from error
    try:
        try:
            output, _ = process.communicate(timeout=live.SCRUB_TIMEOUT_S)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise frame_failed() from error
        if process.returncode != 0 or not output.startswith(b"\xff\xd8"):
            raise frame_failed()
        return output
    finally:
        finalize_process(process)
        slots.release(kind, process)
