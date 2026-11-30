"""Mede revisão em cópia descartável do plano, sem gravar no trabalho de origem.

O stream legado e a janela composta são marcos de backend diferentes. A apresentação
do quadro e a captura de áudio pertencem à instrumentação do navegador.

Modos:
- `baseline`: stream legado da Phase 7 (primeiro fragmento do `/api/stream`).
- `final`: revisão por janelas, o protocolo da Phase 9 no backend: A2 e A3 (janela fria em instantes
  diferentes, com cabeçalho, primeiro byte, primeiro fragmento de vídeo e resposta completa, revisita, tempo
  até o primeiro proxy automático ficar pronto, A21, e primeiro fragmento do áudio contínuo com sua taxa de
  entrega, P11), A6 (reabertura
  da interface servindo a mesma série de janelas), A5 (alteração de um trecho do plano e contagem das janelas
  recompostas) e o custo fixo por janela separado do encode (P12).
- `browser`: A1 a A4 e A6 no Chrome real, por um driver Node externo ao repositório (a ferramenta Playwright
  da P6) que injeta `bench_review_browser.js`; a interface do trabalho isolado sobe e para por `ui start` e
  `ui stop`.

GPU (phase 9, passo 4): o produto usa NVDEC e NVENC quando existem e não tem opção para desligá-los. A medição
"com a CPU forçada" é só desta bench e em processo (`--force-cpu`): o servidor da interface sobe numa thread deste
processo (`InProcessInterface`) com `ui.review.detect_gpu` substituído por falso, o que dá a mesma API HTTP e os
mesmos FFmpeg, só sem GPU; vale para o modo `final`. Todo resultado traz `gpu` com o estado da GPU (memória usada, uso
da GPU, do encoder e do decoder e os processos que a usam) antes e depois, porque a máquina e a GPU são compartilhadas.

O caso frio é sempre um trabalho isolado novo, nunca o descarte de um cache dentro de um trabalho que já
serviu janelas: assim o mesmo protocolo vale antes e depois da persistência do cache e da pré-carga. A
medição que antecede uma mudança e a que a segue usam o mesmo modo e o mesmo código; o `head`, os hashes do
código e o `--label` do JSON dizem em que estado do produto cada uma foi tomada. O trabalho de origem e as
fontes são somente leitura e conferidos antes e depois (`original_identity`, `sources_identity`).

Pré-carga (phase 9, passo 8, P19): o servidor que a bench sobe herda o ambiente, e `EDITOR_UI_PRELOAD=0` desliga a
pré-carga do episódio inteiro (chave interna do produto, sem opção em `ui start`). As comparações de A5, A6 e A21
contra a linha de base rodam com ela desligada, porque a linha de base não pré-carrega e a pré-carga prepara janelas
que ninguém pediu, o que muda o que `hit` e `miss` significam; a medição com a pré-carga ligada é registrada à parte.
Todo resultado traz `preload` com o estado em que foi tomado. O proxy automático é reconhecido pelo `kind` do manifesto
do cache (`cache_kinds`), nunca por um `.mp4` novo qualquer: com a pré-carga ligada a janela também publica `.mp4`.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import ctypes
from ctypes import wintypes
from datetime import datetime
from fractions import Fraction
import functools
import hashlib
import http.client
import http.cookiejar
import io
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

import editor
from editor.dependencies import has_reparse_ancestor, is_regular_path
from editor import dependencies
from editor.contracts import CliError
from editor.render import live
from editor.ui import playback as ui_playback
from editor.ui import review as ui_review
from editor.ui import server as ui_server
from editor.ui import sessions as ui_sessions
from editor.ui import state as ui_state
from editor.ui.limits import PRELOAD_ENV
from editor.ui.review import REVIEW_WINDOW_SECONDS
from editor.workdir import resolve_source_path


class _ProcessEntry(ctypes.Structure):
    """Estrutura Toolhelp usada para enumerar apenas descendentes do servidor da medição."""
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("priority", ctypes.c_long), ("flags", wintypes.DWORD),
                ("exe", wintypes.WCHAR * 260)]


class _MemoryCounters(ctypes.Structure):
    """Contadores de memória do processo fornecidos pelo Windows."""
    _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                ("peak", ctypes.c_size_t), ("working", ctypes.c_size_t),
                ("paged_peak", ctypes.c_size_t), ("paged", ctypes.c_size_t),
                ("nonpaged_peak", ctypes.c_size_t), ("nonpaged", ctypes.c_size_t),
                ("pagefile", ctypes.c_size_t), ("pagefile_peak", ctypes.c_size_t)]


def _process_tree(root_pid: int) -> list[dict]:
    """Amostra CPU acumulada e working set dos processos vivos da árvore no Windows."""
    if os.name != "nt":
        raise RuntimeError("A medição de recursos requer Windows nativo.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MemoryCounters), wintypes.DWORD]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == wintypes.HANDLE(-1).value:
        raise OSError("Não foi possível enumerar processos.")
    parents = {}
    try:
        entry = _ProcessEntry(); entry.size = ctypes.sizeof(entry)
        ok = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            parents[entry.pid] = entry.parent
            ok = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    selected = {root_pid}
    while True:
        extra = {pid for pid, parent in parents.items() if parent in selected} - selected
        if not extra:
            break
        selected.update(extra)
    values = []
    for pid in sorted(selected):
        handle = kernel.OpenProcess(0x1000 | 0x0010, False, pid)
        if not handle:
            continue  # processo pode terminar entre o snapshot e a leitura
        try:
            created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
            memory = _MemoryCounters(); memory.size = ctypes.sizeof(memory)
            if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                          ctypes.byref(kernel_time), ctypes.byref(user_time)):
                continue
            if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.size):
                continue
            def ticks(value):
                return (value.dwHighDateTime << 32) | value.dwLowDateTime
            values.append({"pid": pid, "cpu_s": (ticks(kernel_time) + ticks(user_time)) / 10_000_000,
                           "working_set_bytes": memory.working, "peak_working_set_bytes": memory.peak})
        finally:
            kernel.CloseHandle(handle)
    return values


class _ResourceSampler:
    """Guarda amostras brutas: processos muito curtos podem terminar entre duas leituras."""
    def __init__(self, pid: int):
        self.pid = pid
        self.samples = []
        self.error = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.is_set():
            try:
                self.samples.append({"clock_s": time.perf_counter(), "processes": _process_tree(self.pid)})
            except OSError as error:
                self.error = str(error)
                break
            self.stop.wait(.25)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


def validate_paths(original: Path, output: Path) -> tuple[Path, Path]:
    """Recusa origem insegura e saída já existente, inclusive aliases e reparse points."""
    original = Path(os.path.abspath(original))
    output = Path(os.path.abspath(output))
    if not is_regular_path(original, directory=True) or has_reparse_ancestor(original):
        raise ValueError("O trabalho de origem deve ser um diretório regular.")
    if output == original or original in output.parents:
        raise ValueError("A saída deve estar fora do trabalho original.")
    parent = output.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not is_regular_path(parent, directory=True) or has_reparse_ancestor(parent):
        raise ValueError("O diretório de saída deve ser regular.")
    if os.path.lexists(output):
        raise ValueError("A saída já existe; informe um caminho novo.")
    return original, output


def isolated_plan(original: Path) -> dict:
    """Resolve fontes relativas contra o original; mídia e plano originais não são modificados."""
    path = resolve_source_path(original / "plan.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("sources"), list):
        raise ValueError("Plano inválido.")
    for source in document["sources"]:
        raw = source.get("path") if isinstance(source, dict) else None
        if not isinstance(raw, str) or not raw:
            raise ValueError("Fonte inválida.")
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = original / candidate
        source["path"] = str(resolve_source_path(candidate))
    return document


def _request(opener, base: str, path: str, body: dict | None = None):
    """Usa sessão HTTP local, sem imprimir cookie, URL de entrada ou lease."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {} if data is None else {"Origin": base, "Content-Type": "application/json"}
    return opener.open(urllib.request.Request(base + path, data=data, headers=headers), timeout=120)


def _json(opener, base: str, path: str, body: dict | None = None) -> dict:
    with _request(opener, base, path, body) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError("A API recusou a operação de benchmark.")
    return result["data"]


def _cli(workdir: Path, action: str) -> dict:
    """Usa o Python e PYTHONPATH recebidos, preservando a versão selecionada pelo operador."""
    cmd = [sys.executable, "-B", "-m", "editor", "ui", action, "--workdir", str(workdir)]
    if action == "start":
        cmd.append("--no-open")
    cmd.append("--json")
    result = subprocess.run(cmd, capture_output=True, check=True, timeout=60)
    data = json.loads(result.stdout)
    if not data.get("ok"):
        raise RuntimeError("A CLI recusou a operação de benchmark.")
    return data["data"]


def _first_fragment(response, sink=None) -> int:
    """Lê boxes até o primeiro mdat sem manter áudio nem vídeo em memória."""
    total = 0
    while True:
        header = response.read(8)
        if len(header) != 8:
            raise RuntimeError("O stream terminou antes do primeiro fragmento.")
        if sink is not None:
            sink.write(header)
        size, kind = struct.unpack(">I4s", header)
        total += 8
        if size == 1:
            extended = response.read(8)
            if len(extended) != 8:
                raise RuntimeError("Cabeçalho de mídia truncado.")
            if sink is not None:
                sink.write(extended)
            size = struct.unpack(">Q", extended)[0]
            total += 8
            remaining = size - 16
        else:
            remaining = size - 8
        if remaining < 0 or size == 0:
            raise RuntimeError("Cabeçalho de mídia inválido.")
        while remaining:
            block = response.read(min(remaining, 65536))
            if not block:
                raise RuntimeError("Fragmento de mídia truncado.")
            if sink is not None:
                sink.write(block)
            total += len(block)
            remaining -= len(block)
        if kind == b"mdat":
            return total


def _trim_to_boxes(payload: bytes) -> bytes:
    """Corta o payload no fim da última caixa MP4 completa, para o FFprobe não ler um fragmento truncado."""
    offset = 0
    while offset + 8 <= len(payload):
        size = struct.unpack(">I", payload[offset:offset + 4])[0]
        if size == 1:
            if offset + 16 > len(payload):
                break
            size = struct.unpack(">Q", payload[offset + 8:offset + 16])[0]
        if size < 8 or offset + size > len(payload):
            break
        offset += size
    return payload[:offset]


def packet_times(path: Path) -> dict:
    """Extrai PTS/DTS e time bases reais do MP4 recebido, sem decodificação nem hipóteses de taxa."""
    ffprobe = dependencies.resolve_executable("ffprobe")
    command = [str(ffprobe), "-v", "error", "-show_entries",
               "stream=index,codec_type,time_base,avg_frame_rate:packet=stream_index,pts,dts,duration,pts_time,dts_time,duration_time,pos,size",
               "-of", "json", str(path)]
    result = subprocess.run(command, capture_output=True, check=True, timeout=60)
    return json.loads(result.stdout)


def _probe_payload(root: Path, payload: bytes) -> dict:
    """Sonda bytes recebidos em arquivo próprio e descarta somente esse arquivo ao final."""
    descriptor, name = tempfile.mkstemp(prefix="probe-", suffix=".mp4", dir=root)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
        return packet_times(Path(name))
    finally:
        Path(name).unlink(missing_ok=True)


def pcm_reference(root: Path, target: float, *, seconds: int = 11) -> dict:
    """Lê prefixo PCM do grafo contínuo a partir de T, sem aplicar EOF no filtro por janela."""
    from editor.plan.validation import attach_ducking_speech, load_validated_plan
    from editor.render import live

    document, validation = load_validated_plan(root)
    # Plano com ducking precisa da fala da análise, como a preview, a full e a revisão (registro de 2026-11-22).
    attach_ducking_speech(Path(root), document, validation)
    state = live.prepare_review_audio(root, document, validation, target)
    if not state.graph.audio_label:
        return {"target_s": target, "silent": True}
    rate = live.LIVE_AUDIO_SAMPLE_RATE
    count = seconds * rate * 2 * 4  # duas janelas nominais e um segundo após a segunda emenda
    output = ["-map", f"[{state.graph.audio_label}]", "-ac", "2", "-ar", str(rate), "-f", "f32le", "pipe:1"]
    started = time.perf_counter()
    data = bytearray()
    with live.filter_script(root, state) as script:
        command = [str(dependencies.resolve_executable("ffmpeg")), *live.live_arguments(state, script, output)]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        timeout = threading.Timer(120, lambda: process.kill() if process.poll() is None else None)
        timeout.start()
        try:
            with _ResourceSampler(process.pid) as resources:
                while len(data) < count:
                    block = process.stdout.read(min(65536, count - len(data)))
                    if not block:
                        break
                    data.extend(block)
                elapsed = time.perf_counter() - started
        finally:
            timeout.cancel()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
            process.stdout.close()
    if len(data) != count:
        raise RuntimeError("A referência PCM terminou antes do prefixo solicitado.")
    descriptor, name = tempfile.mkstemp(prefix="reference-", suffix=".f32le", dir=root)
    with os.fdopen(descriptor, "wb") as output_file:
        output_file.write(data)
    frame_rate = live.review_frame_rate(document, validation)
    first_frame = live.review_frame_index(target, validation["timeline"]["duration_seconds"], frame_rate)
    return {"target_s": target, "origin_s": state.start_s, "first_frame": first_frame,
            "rate_num": frame_rate.numerator, "rate_den": frame_rate.denominator,
            "duration_s": seconds, "sample_rate": rate, "sample_frames": len(data) // 8,
            "channels": 2, "format": "f32le", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "path": name, "elapsed_s": elapsed, "resource_samples": resources.samples, "resource_error": resources.error,
            "normalizer_origin": "iniciado uma vez na origem efetiva; leitura termina sem truncar o grafo"}

# --- Medição da Phase 9: grade, alteração, custo por janela e entrega de áudio -------------------------------


WINDOW_COUNT = 12
"""Janelas consecutivas servidas nos casos A5 e A6, 60 s de montagem em janelas nominais de 5 s."""
LEAD_WINDOWS = 2
"""Janelas anteriores à alterada que entram na série, para provar que as vizinhas seguem inalteradas."""
COST_CONSECUTIVE = 10
"""Janelas seguidas do custo por janela, a partir dos 45 s; mostram o efeito de o cache crescer."""
COST_SPREAD = (0.15, 0.30, 0.50, 0.65, 0.80, 0.95)
"""Posições relativas das janelas avulsas do custo por janela, para cobrir conteúdos diferentes."""
AUDIO_WALL_LIMIT_S = 25.0
"""Prazo de relógio da leitura do áudio contínuo; a taxa de entrega vem do que chegou até lá."""
AUDIO_BYTES_LIMIT = 32 * 1024 * 1024
"""Teto de bytes lidos do áudio contínuo, só para a medição nunca crescer sem limite."""
DEFAULT_TARGETS = (45, 900)
"""Instantes dos casos A2 e A3 do protocolo da Phase 8, preservados como padrão."""
CASES = ("first", "reopen", "cost", "pcm")
"""Casos do modo `final`: janela fria (A2, A3, A21 e áudio), reabertura e alteração (A6, A5), custo por janela (P12) e
referência PCM. O padrão roda todos; `--cases` permite complementar uma medição só com os que faltam."""
PROXY_START_GRACE_S = 15.0
"""Prazo, depois da janela completa, para o servidor começar a preparar um proxy; sem isso a fonte não é elegível."""
PROXY_WAIT_S = 900.0
"""Teto de espera pelo primeiro proxy automático, desde o primeiro pedido da janela fria."""
HEARTBEAT_S = 30.0
GPU_SAMPLE_S = 1.0
"""Intervalo entre duas leituras do `nvidia-smi` enquanto um proxy automático está em preparo."""
"""Intervalo de renovação do vínculo durante a espera, o mesmo que a página usa; sem ele o servidor descarta o proxy."""
RESOLUTION = "1/2"
"""Resolução padrão da revisão, a mesma que a interface inicia; `full` entra só como amostra informativa."""
BACKGROUND_SAMPLE_S = 3.0
"""Duração de cada amostra da carga de CPU de fundo, tomada com a interface e o FFmpeg desta medição parados."""


def window_bounds(rate: Fraction, duration_s: float, seconds: float) -> tuple[int, int, int]:
    """Janela nominal que contém `seconds`: índice, primeiro quadro e fim exclusivo, pela grade do produto.

    Usa `review_frame_index` do próprio produto e a mesma aritmética racional de `ReviewManager.video`,
    sem arredondar a taxa: em 30000/1001 a janela 0 termina no quadro 149, não no 150 do múltiplo nominal.
    """
    frame = live.review_frame_index(seconds, duration_s, rate)
    total = math.ceil(Fraction(str(duration_s)) * rate)
    window = math.ceil(Fraction(frame + 1, 1) / rate / REVIEW_WINDOW_SECONDS) - 1
    first = math.floor(window * REVIEW_WINDOW_SECONDS * rate)
    end = min(total, math.floor((window + 1) * REVIEW_WINDOW_SECONDS * rate))
    return window, first, end


def window_count(rate: Fraction, duration_s: float) -> int:
    """Quantidade de janelas nominais que cobrem a montagem inteira."""
    return window_bounds(rate, duration_s, max(0.0, duration_s - 1 / float(rate)))[0] + 1


def choose_alteration(document: dict, rate: Fraction, duration_s: float, *,
                      windows: int = WINDOW_COUNT, lead: int = LEAD_WINDOWS) -> dict:
    """Escolhe a menor alteração determinística do plano: um caractere no texto da primeira camada de texto.

    Devolve a série de janelas a servir (`windows`), as que a camada alcança (`changed`) e a cópia alterada do
    plano; o `document` recebido nunca muda. A alteração não desloca nenhum segmento, então só as janelas que a
    camada cobre mudam de conteúdo: é o que o caso A5 conta como recomposição esperada.
    """
    layers = document.get("layers") or []
    index = next((position for position, layer in enumerate(layers) if isinstance(layer, dict)
                  and layer.get("type") == "text" and isinstance(layer.get("text"), str) and layer["text"]), None)
    if index is None:
        raise ValueError("O plano não tem camada de texto para alterar.")
    layer = layers[index]
    total = window_count(rate, duration_s)
    first_changed = int(layer["start_s"] // REVIEW_WINDOW_SECONDS)
    last_changed = min(total - 1, math.ceil(layer["end_s"] / REVIEW_WINDOW_SECONDS) - 1)
    start = max(0, min(first_changed - lead, total - 1))
    selected = list(range(start, min(total, start + windows)))
    altered = copy.deepcopy(document)
    altered["layers"][index]["text"] = layer["text"] + "."
    return {"layer": index, "windows": selected,
            "changed": [window for window in range(first_changed, last_changed + 1) if window in selected],
            "altered": altered}


def cost_windows(rate: Fraction, duration_s: float) -> list[int]:
    """Janelas do custo por janela: dez seguidas a partir dos 45 s e seis avulsas espalhadas pela montagem."""
    total = window_count(rate, duration_s)
    base = window_bounds(rate, duration_s, min(45.0, max(0.0, duration_s - 1 / float(rate))))[0]
    chosen = set(range(base, min(total, base + COST_CONSECUTIVE)))
    for fraction in COST_SPREAD:
        chosen.add(window_bounds(rate, duration_s, min(duration_s * fraction, max(0.0, duration_s - 1 / float(rate))))[0])
    return sorted(chosen)


class _Stage:
    """Contexto de um estágio do `StageClock`; só fecha o que abriu, inclusive em outra thread."""
    def __init__(self, clock: "StageClock", name: str) -> None:
        self.clock, self.name, self.opened = clock, name, False

    def __enter__(self) -> "_Stage":
        self.opened = self.clock.open(self.name)
        return self

    def __exit__(self, *_) -> None:
        if self.opened:
            self.clock.close(self.name)


class StageClock:
    """Cronômetro de estágios aninhados com tempo exclusivo: o interno sai do externo, sem contar duas vezes.

    Só a thread que o criou é medida. Os trabalhos de fundo do servidor (proxies) usam as mesmas funções
    instrumentadas em outras threads e ficam fora da conta do estágio da janela medida.
    """
    def __init__(self, clock=time.perf_counter) -> None:
        self._clock = clock
        self._owner = threading.get_ident()
        self._stack: list[list] = []
        self.totals: dict[str, float] = {}
        self.calls: dict[str, int] = {}

    def open(self, name: str) -> bool:
        """Abre um estágio; devolve falso, sem efeito, quando chamado fora da thread medida."""
        if threading.get_ident() != self._owner:
            return False
        self._stack.append([name, self._clock(), 0.0])
        return True

    def close(self, name: str) -> None:
        """Fecha o estágio do topo; fechar outro, ou um que não está aberto, é erro de medição."""
        if threading.get_ident() != self._owner:
            return
        if not self._stack or self._stack[-1][0] != name:
            raise RuntimeError(f"O estágio {name} não está aberto.")
        _, started, nested = self._stack.pop()
        elapsed = self._clock() - started
        self.totals[name] = self.totals.get(name, 0.0) + elapsed - nested
        self.calls[name] = self.calls.get(name, 0) + 1
        if self._stack:
            self._stack[-1][2] += elapsed

    def is_open(self, name: str) -> bool:
        """Se o estágio está no topo da pilha da thread medida."""
        return threading.get_ident() == self._owner and bool(self._stack) and self._stack[-1][0] == name

    def stage(self, name: str) -> _Stage:
        """Contexto `with` de um estágio."""
        return _Stage(self, name)

    def unwind(self) -> None:
        """Descarta estágios abertos e totais depois de uma janela que falhou no meio de um estágio."""
        self._stack.clear()
        self.totals.clear()
        self.calls.clear()

    def reset(self) -> None:
        """Zera os totais entre duas janelas; a pilha deve estar vazia."""
        if self._stack:
            raise RuntimeError("Há estágio aberto.")
        self.totals.clear()
        self.calls.clear()


def delivery_profile(packets: list[dict], arrivals: list[tuple[float, int]], *, window_s: float = 10.0) -> dict:
    """Taxa de entrega de um stream em múltiplos do tempo real, pela posição dos pacotes no arquivo recebido.

    `arrivals` são pares (relógio desde o pedido, bytes acumulados recebidos); cada pacote conta como entregue
    na primeira chegada que cobre seu último byte. A taxa de cada janela de mídia é a duração dela dividida pelo
    relógio entre a disponibilidade do início e a do fim; a primeira inclui a latência até o primeiro fragmento,
    que é o que o operador espera ao dar play. Pacote não coberto por nenhuma chegada é ignorado.
    """
    ordered = sorted(arrivals)
    delivered: list[tuple[float, float, float]] = []  # (fim na mídia, início na mídia, relógio de entrega)
    for packet in packets:
        end_byte = int(packet["pos"]) + int(packet["size"])
        arrival = next((wall for wall, received in ordered if received >= end_byte), None)
        if arrival is None:
            continue
        start = float(packet["pts_time"])
        delivered.append((start + float(packet["duration_time"]), start, arrival))
    if not delivered:
        raise ValueError("Nenhum pacote foi coberto pelas chegadas informadas.")
    delivered.sort()
    origin = min(item[1] for item in delivered)
    media_s = delivered[-1][0] - origin
    wall_s = max(item[2] for item in delivered)

    def wall_at(media: float) -> float:
        """Relógio em que a mídia até `media` segundos já tinha chegado."""
        return next(arrival for end, _, arrival in delivered if end - origin >= media - 1e-9)

    windows = []
    for index in range(int(media_s // window_s)):
        begin = wall_at(index * window_s) if index else 0.0
        delta = wall_at((index + 1) * window_s) - begin
        windows.append({"start_media_s": index * window_s, "wall_s": delta,
                        "x_realtime": window_s / delta if delta > 0 else None})
    rates = [item["x_realtime"] for item in windows if item["x_realtime"] is not None]
    return {"first_packet_wall_s": min(item[2] for item in delivered), "media_s": media_s, "wall_s": wall_s,
            "overall_x_realtime": media_s / wall_s if wall_s > 0 else None, "windows": windows,
            "min_window_x_realtime": min(rates) if rates else None, "window_s": window_s}


def resource_summary(samples: list[dict]) -> dict:
    """Resume as amostras brutas: CPU acumulada final de cada processo visto e o maior working set."""
    last: dict[int, float] = {}
    peak = 0
    for sample in samples:
        for process in sample["processes"]:
            last[process["pid"]] = process["cpu_s"]
            peak = max(peak, process["peak_working_set_bytes"])
    return {"samples": len(samples), "processes_seen": len(last), "cpu_s_observed": round(sum(last.values()), 3),
            "peak_working_set_bytes": peak}


def system_cpu_load(seconds: float) -> dict:
    """Fração de CPU ocupada no sistema inteiro durante `seconds`, para anotar a carga de fundo da máquina.

    Mede o sistema todo (`GetSystemTimes`): chamada com a interface e o FFmpeg desta medição parados, o valor é
    a carga dos outros processos da máquina compartilhada.
    """
    if os.name != "nt":
        raise RuntimeError("A carga de CPU do sistema requer Windows nativo.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemTimes.argtypes = [ctypes.POINTER(wintypes.FILETIME)] * 3

    def read() -> tuple[int, int, int]:
        idle, kernel_time, user = (wintypes.FILETIME() for _ in range(3))
        if not kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel_time), ctypes.byref(user)):
            raise OSError("Não foi possível ler os tempos do sistema.")
        return tuple((item.dwHighDateTime << 32) | item.dwLowDateTime for item in (idle, kernel_time, user))

    started = time.perf_counter()
    first = read()
    time.sleep(seconds)
    second = read()
    idle = second[0] - first[0]
    total = (second[1] - first[1]) + (second[2] - first[2])  # o tempo de kernel já inclui o ocioso
    return {"busy_percent": round(100 * (1 - idle / total), 1) if total > 0 else 0.0,
            "seconds": round(time.perf_counter() - started, 3), "logical_cpus": os.cpu_count()}


def original_identity(original: Path) -> dict:
    """Impressão do trabalho de origem: hashes de plano e aprovação e a listagem rasa dele e de `.tmp`.

    Qualquer arquivo, pasta (`proxy/`, `.review-cache`) ou alteração de tamanho e data que a medição deixasse no
    original muda esta impressão; as fontes, que ficam fora do trabalho, têm `sources_identity`.
    """
    def digest(name: str) -> str | None:
        path = original / name
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None

    def listing(directory: Path) -> list | None:
        if not directory.is_dir():
            return None
        # `os.stat` por caminho, não `DirEntry.stat`: no NTFS a cópia dos tempos no índice do diretório
        # atrasa em relação ao arquivo recém-escrito e daria duas leituras diferentes do mesmo estado.
        entries = []
        for name in os.listdir(directory):
            info = os.stat(directory / name)
            entries.append([name, info.st_size, info.st_mtime_ns, stat.S_ISDIR(info.st_mode)])
        return sorted(entries)

    return {"plan_sha256": digest("plan.json"), "approval_sha256": digest("approval.json"),
            "top_level": listing(original), "tmp": listing(original / ".tmp")}


def sources_identity(document: dict) -> list[dict]:
    """Tamanho, data de modificação e identidade física de cada fonte do plano, para comparar antes e depois."""
    result = []
    for source in document["sources"]:
        info = Path(source["path"]).stat()
        result.append({"id": source["id"], "size": info.st_size, "mtime_ns": info.st_mtime_ns,
                       "device": info.st_dev, "file_id": info.st_ino})
    return result


def cache_stats(root: Path) -> dict:
    """Arquivos e bytes do cache de revisão do trabalho, sem seguir links."""
    directory = root / ".tmp" / ".review-cache"
    files = size = 0
    if directory.is_dir():
        for item in os.scandir(directory):
            try:
                if item.is_file(follow_symlinks=False):
                    files += 1
                    size += item.stat(follow_symlinks=False).st_size
            except FileNotFoundError:
                continue  # o preparo pode publicar ou descartar entre as leituras
    return {"files": files, "bytes": size}


def first_fragment_end(payload: bytes) -> int:
    """Fim do primeiro `mdat`: o primeiro fragmento reproduzível de um MP4 fragmentado (ftyp, moov, moof, mdat).

    Sem `mdat` completo vale o que chegou, e um MP4 com um só `mdat` devolve o arquivo inteiro: nesse caso o
    primeiro fragmento coincide com a resposta completa, que é o dado que a medição quer mostrar.
    """
    offset = 0
    while offset + 8 <= len(payload):
        size, kind = struct.unpack(">I4s", payload[offset:offset + 8])
        header = 8
        if size == 1:
            if offset + 16 > len(payload):
                break
            size, header = struct.unpack(">Q", payload[offset + 8:offset + 16])[0], 16
        if size < header or offset + size > len(payload):
            break
        offset += size
        if kind == b"mdat":
            return offset
    return len(payload)


def arrival_at(arrivals: list[tuple[float, int]], offset: int) -> float:
    """Relógio da primeira chegada cujo total de bytes já cobre `offset`."""
    for wall, received in arrivals:
        if received >= offset:
            return wall
    raise ValueError("Nenhuma chegada cobre o deslocamento pedido.")


def read_with_arrivals(response, started: float) -> tuple[bytes, list[tuple[float, int]]]:
    """Lê a resposta por inteiro registrando, a cada leitura, o relógio desde `started` e os bytes acumulados."""
    payload = bytearray()
    arrivals: list[tuple[float, int]] = []
    while block := response.read1(65536):
        payload.extend(block)
        arrivals.append((time.perf_counter() - started, len(payload)))
    return bytes(payload), arrivals


def cache_listing(root: Path) -> dict:
    """Arquivos do cache de revisão por nome e tamanho: `published` (`.mp4`) e `parts` (`.part`, em preparo).

    Um proxy automático é o `.mp4` que aparece depois da janela, precedido por um `.part`. O tamanho vem de
    `os.stat` por caminho, não de `DirEntry.stat`, que no NTFS atrasa em relação ao arquivo recém-escrito.
    """
    directory = root / ".tmp" / ".review-cache"
    result: dict = {"published": {}, "parts": {}}
    if not directory.is_dir():
        return result
    for name in os.listdir(directory):
        if not name.endswith((".mp4", ".part")):
            continue
        try:
            info = os.stat(directory / name)
        except FileNotFoundError:
            continue  # o preparo pode publicar ou descartar entre as leituras
        if stat.S_ISREG(info.st_mode):
            result["published" if name.endswith(".mp4") else "parts"][name] = info.st_size
    return result


def cache_kinds(root: Path) -> dict[str, str]:
    """Tipo de cada derivado publicado, lido do manifesto do cache: `window` ou `proxy` (o `kind` de `ui/review.py`).

    O manifesto é a fonte única do que o servidor publicou e é trocado por `os.replace`, então uma leitura nunca vê o
    arquivo pela metade; mesmo assim, manifesto ausente, ilegível ou fora da forma vale como vazio, porque a bench só
    mede e não deve falhar por uma troca em andamento. O `.part` em preparo não tem `kind` e fica de fora.
    """
    manifest = root / ".tmp" / ui_review.CACHE_DIRECTORY / ui_review._MANIFEST
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: entry["kind"] for name, entry in data.items()
            if isinstance(entry, dict) and entry.get("kind") in ("window", "proxy")}


def preload_enabled() -> bool:
    """Se o servidor que esta bench sobe pré-carrega o episódio: só o valor `0` da chave interna a desliga."""
    return os.environ.get(PRELOAD_ENV) != "0"


class Workdirs:
    """Trabalhos isolados novos, cada um só com a cópia do plano: é o que define o caso frio.

    `force_cpu` escolhe a interface em processo sem GPU (`InProcessInterface`) no lugar da do `ui start`.
    """
    def __init__(self, base: Path, document: dict, force_cpu: bool = False) -> None:
        self.base, self.document, self.count, self.force_cpu = base, document, 0, force_cpu
        base.mkdir(parents=True, exist_ok=True)

    def interface(self, root: Path) -> "Interface":
        """Interface do trabalho: a do produto (`ui start`) ou, com a CPU forçada, a que roda neste processo."""
        return InProcessInterface(root) if self.force_cpu else Interface(root)

    def new(self, document: dict | None = None) -> Path:
        """Cria `w<N>` com `plan.json`; fontes seguem pelo caminho absoluto e nunca são copiadas."""
        root = self.base / f"w{self.count}"
        self.count += 1
        root.mkdir()
        (root / "plan.json").write_text(json.dumps(document or self.document, ensure_ascii=False), encoding="utf-8")
        return root


class Interface:
    """Interface real de um trabalho isolado: sobe por `ui start` e só é encerrada por `ui stop`.

    Nunca mata processo por conta própria: o encerramento é o do produto, com prova de identidade pela porta.
    `stop` é idempotente, então o `finally` do chamador pode repeti-lo sem efeito.
    """
    def __init__(self, root: Path) -> None:
        self.root = root
        self.instance: dict | None = None
        self.opener = None
        self.base = ""
        self.plan: dict = {}

    def _launch(self) -> dict:
        """Sobe o servidor e devolve `{url, port, pid}`: aqui, pelo `ui start` do produto."""
        return _cli(self.root, "start")

    def _shutdown(self) -> None:
        """Encerra o que `_launch` subiu: aqui, pelo `ui stop` do mesmo trabalho."""
        _cli(self.root, "stop")

    def start(self) -> None:
        """Sobe a interface, troca o token por cookie e espera o plano ficar `ready`."""
        self.instance = self._launch()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        with self.opener.open(self.instance["url"], timeout=30):
            pass
        self.base = f"http://127.0.0.1:{self.instance['port']}"
        deadline = time.monotonic() + 300
        while True:
            state = self.json("/api/state")
            if state["state"] == "ready":
                break
            if time.monotonic() >= deadline or state["state"] in ("invalid", "outdated"):
                raise RuntimeError("O plano isolado não ficou pronto.")
            time.sleep(.1)
        self.plan = state["plan"]

    def stop(self) -> None:
        """Encerra a interface; sem instância subida por esta classe, não faz nada."""
        if self.instance is not None:
            self.instance = None
            self._shutdown()

    def restart(self) -> None:
        """Para e sobe de novo a interface do mesmo trabalho, como o operador que fecha e reabre."""
        self.stop()
        self.start()

    def json(self, path: str, body: dict | None = None) -> dict:
        """Chamada JSON autenticada; recusa de envelope vira erro, sem cookie nem token no texto."""
        return _json(self.opener, self.base, path, body)

    def __enter__(self) -> "Interface":
        try:
            self.start()
        except BaseException:
            self.stop()
            raise
        return self

    def __exit__(self, *_) -> None:
        self.stop()


class InProcessInterface(Interface):
    """A mesma interface HTTP real, mas com o servidor numa thread deste processo e sem GPU (só para a bench).

    `ui.review.detect_gpu` fica falso enquanto a instância vive, então a janela lê pela CPU e o proxy automático
    usa `libx264`, que é o que "CPU forçada" quer dizer, sem opção nova no produto. Não há `ui start`: nada é
    registrado em `.tmp/ui-instance.json`, e `stop` fecha o servidor e os FFmpeg filhos (`UiServer.close`) e devolve
    a detecção original. O `pid` é o deste processo, e o amostrador de recursos soma os FFmpeg filhos dele.
    """
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._server: ui_server.UiServer | None = None
        self._thread: threading.Thread | None = None
        self._patch: contextlib.AbstractContextManager | None = None

    def _launch(self) -> dict:
        self._patch = mock.patch.object(ui_review, "detect_gpu", lambda: False)
        self._patch.__enter__()
        try:
            self._server = ui_server.UiServer(self.root, log=lambda line: None)
            self._thread = threading.Thread(target=self._server.run, daemon=True)
            self._thread.start()
        except BaseException:
            self._patch.__exit__(None, None, None)
            self._patch = None
            raise
        return {"url": f"http://127.0.0.1:{self._server.port}/?token={self._server.token}",
                "port": self._server.port, "pid": os.getpid()}

    def _shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
        if self._thread is not None:
            self._thread.join(timeout=30)
        self._server = self._thread = None
        if self._patch is not None:
            self._patch.__exit__(None, None, None)
            self._patch = None


def gpu_snapshot() -> dict:
    """Estado da GPU agora, pelo `nvidia-smi`: memória, uso da GPU, do encoder e do decoder, e quem a usa.

    A GPU da máquina é compartilhada com outros processos; é o dado que diz quanta VRAM e quanto uso já eram de outros
    quando a medição rodou. Sem `nvidia-smi` ou sem resposta, devolve `{"available": False}` em vez de falhar.
    """
    exe = shutil.which("nvidia-smi")
    if exe is None:
        return {"available": False}
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        query = subprocess.run(
            [exe, "--query-gpu=name,memory.used,memory.total,utilization.gpu,utilization.encoder,utilization.decoder,"
                  "encoder.stats.sessionCount", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15, check=True, creationflags=flags).stdout.strip().splitlines()[0]
        name, used, total, gpu, encoder, decoder, sessions = (item.strip() for item in query.split(","))
        apps = subprocess.run([exe, "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
                              capture_output=True, text=True, timeout=15, check=False, creationflags=flags).stdout
        return {"available": True, "name": name, "memory_used_mib": int(used), "memory_total_mib": int(total),
                "utilization_gpu_percent": int(gpu), "utilization_encoder_percent": int(encoder),
                "utilization_decoder_percent": int(decoder),
                "encoder_sessions": int(sessions) if sessions.isdigit() else None,
                "compute_apps": [line.strip() for line in apps.splitlines() if line.strip()],
                "at": datetime.now().astimezone().isoformat()}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return {"available": False}


def open_review(ui: Interface, resolution: str, seconds: float) -> dict:
    """Abre o vínculo de revisão da versão exibida, no instante e na resolução pedidos."""
    plan = ui.plan
    return ui.json("/api/review/open", {"plan_sha256": plan["plan_sha256"],
        "sources_fingerprint": plan["sources_fingerprint"], "res": resolution, "t": str(seconds)})


def fetch_window(ui: Interface, lease: str, frame: int) -> dict:
    """Pede uma janela ao servidor e devolve relógio, tamanho e hit ou miss; falha vira registro, não exceção."""
    query = urllib.parse.urlencode({"lease": lease, "frame": frame})
    started = time.perf_counter()
    try:
        with _request(ui.opener, ui.base, "/api/review/video?" + query) as response:
            payload = response.read()
            headers = {name: response.headers.get(name) for name in
                       ("X-Editor-Cache", "X-Editor-First-Frame", "X-Editor-End-Frame")}
    except (OSError, http.client.HTTPException) as error:
        return {"frame": frame, "elapsed_s": time.perf_counter() - started, "error": type(error).__name__,
                "cache": None}
    first = int(headers["X-Editor-First-Frame"])
    if first != frame:
        raise RuntimeError("A janela devolvida não começa no quadro pedido; a grade da bench divergiu do produto.")
    return {"frame": frame, "elapsed_s": time.perf_counter() - started, "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(), "cache": headers["X-Editor-Cache"],
            "end_frame": int(headers["X-Editor-End-Frame"])}


def serve_windows(ui: Interface, lease: str, rate: Fraction, windows: list[int], changed: list[int]) -> dict:
    """Serve a série de janelas em ordem e conta quantas foram recompostas (`miss`) e quantas vieram do cache."""
    requests = []
    started = time.perf_counter()
    for window in windows:
        item = fetch_window(ui, lease, math.floor(window * REVIEW_WINDOW_SECONDS * rate))
        item["window"] = window
        item["changed"] = window in changed
        requests.append(item)
    return {"requests": requests, "recomposed": sum(item["cache"] == "miss" for item in requests),
            "from_cache": sum(item["cache"] == "hit" for item in requests),
            "failed": sum("error" in item for item in requests), "elapsed_s": time.perf_counter() - started,
            "cache": cache_stats(ui.root)}


def wait_for_plan_change(ui: Interface, previous: str, timeout_s: float = 180.0) -> None:
    """Espera a vigia do servidor publicar a versão nova do plano, como o poll da tela faria."""
    deadline = time.monotonic() + timeout_s
    while True:
        state = ui.json("/api/state")
        if state["state"] == "ready" and state["plan"]["plan_sha256"] != previous:
            ui.plan = state["plan"]
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("O servidor não publicou a versão alterada do plano.")
        time.sleep(.25)


def wait_for_proxy(root: Path, since: float, window_complete_s: float, *, preload: bool = False,
                   heartbeat=None) -> dict:
    """A21: relógio, desde o primeiro pedido da janela fria, até o primeiro proxy automático ficar publicado.

    O proxy só conta pronto depois de encode, verificação, checksum e publicação no cache, que é quando o manifesto passa
    a trazer uma entrada `kind: "proxy"` (P19: o `.mp4` de uma janela, que a pré-carga também publica, nunca vale). Num
    trabalho recém-criado todo proxy é novo. Com a pré-carga desligada o único encode possível depois da janela
    completa é o do proxy, então o primeiro `.part` marca o início dele e, sem nenhum `.part` nem proxy até
    `PROXY_START_GRACE_S` depois da janela completa, a fonte não é elegível e nada foi agendado. Com a pré-carga ligada
    (`preload`) o `.part` pode ser de uma janela: `part_seen_s` é o primeiro `.part` de qualquer tipo, `scheduled` só
    vale com um proxy publicado e não há prazo de carência, só o teto `PROXY_WAIT_S`. `windows_at_ready` conta as janelas
    que a pré-carga já tinha publicado quando o proxy ficou pronto. `heartbeat` renova o vínculo, sem o qual o servidor
    descarta o proxy.
    """
    result: dict = {"scheduled": False, "window_complete_s": window_complete_s, "part_seen_s": None,
                    "ready_s": None, "timed_out": False, "proxy_bytes": None, "proxies_published": 0,
                    "windows_at_ready": None, "preload": preload, "detection": "manifest-kind",
                    "gpu_samples": [], "parts_peak": 0}
    last_beat = time.perf_counter()
    last_gpu = -GPU_SAMPLE_S
    while True:
        elapsed = time.perf_counter() - since
        listing = cache_listing(root)
        kinds = cache_kinds(root)
        result["parts_peak"] = max(result["parts_peak"], len(listing["parts"]))
        if listing["parts"] and elapsed - last_gpu >= GPU_SAMPLE_S:
            # VRAM e sessões do NVENC enquanto há derivado em preparo (relatório de pressão da GPU compartilhada).
            last_gpu = elapsed
            sample = gpu_snapshot()
            result["gpu_samples"].append({"elapsed_s": round(elapsed, 3), **{key: sample.get(key) for key in (
                "memory_used_mib", "utilization_gpu_percent", "utilization_encoder_percent",
                "utilization_decoder_percent", "encoder_sessions")}})
        if listing["parts"] and result["part_seen_s"] is None:
            result["part_seen_s"] = elapsed
            result["scheduled"] = result["scheduled"] or not preload
        proxies = {name: size for name, size in listing["published"].items() if kinds.get(name) == "proxy"}
        if proxies:
            result.update(scheduled=True, ready_s=elapsed, proxy_bytes=sum(proxies.values()),
                          proxies_published=len(proxies),
                          windows_at_ready=sum(kind == "window" for name, kind in kinds.items()
                                               if name in listing["published"]))
            return result
        if not preload and not result["scheduled"] and elapsed - window_complete_s > PROXY_START_GRACE_S:
            return result
        if elapsed > PROXY_WAIT_S:
            result["timed_out"] = True
            return result
        if heartbeat is not None and time.perf_counter() - last_beat >= HEARTBEAT_S:
            heartbeat()
            last_beat = time.perf_counter()
        time.sleep(.1)


def _timed_request(ui: Interface, path: str, mode: str) -> dict:
    """Um pedido de mídia cronometrado: cabeçalho, primeiro byte, chegadas e resposta completa.

    No modo `final` lê a janela por inteiro registrando cada chegada, de onde saem o primeiro byte e o primeiro
    fragmento (A21); no `baseline` lê só até o primeiro `mdat` do stream legado.
    """
    start = time.perf_counter()
    with _ResourceSampler(ui.instance["pid"]) as resources:
        with _request(ui.opener, ui.base, path) as response:
            headers_s = time.perf_counter() - start
            arrivals: list = []
            if mode == "final":
                payload, arrivals = read_with_arrivals(response, start)
                size = len(payload)
                digest = hashlib.sha256(payload).hexdigest()
            else:
                buffer = io.BytesIO()
                size = _first_fragment(response, buffer)
                payload = buffer.getvalue()
                digest = None
            headers = {name: response.headers.get(name) for name in
                ("X-Editor-Cache", "X-Editor-First-Frame", "X-Editor-End-Frame", "X-Editor-Rate", "X-Editor-Codec")}
        elapsed = time.perf_counter() - start
    return {"start": start, "elapsed_s": elapsed, "headers_s": headers_s, "arrivals": arrivals, "payload": payload,
            "bytes": size, "sha256": digest, "headers": headers, "resources": resources}


def case_first_window(workdirs: Workdirs, mode: str, repetition: int, target: float,
                      resolution: str = RESOLUTION) -> list[dict]:
    """A2 e A3 no backend: janela fria num trabalho isolado novo, revisita, proxy automático e áudio contínuo.

    A janela que o servidor recusa (validação do vídeo, HTTP 500) vira uma amostra com `error`: é comportamento do
    produto na linha de base, não falha da medição, e o caso segue com o áudio.
    """
    root = workdirs.new()
    samples: list[dict] = []
    with workdirs.interface(root) as ui:
        before = cache_stats(root)
        if before["files"]:
            raise RuntimeError("A execução fria encontrou derivados anteriores.")
        lease = None
        try:
            if mode == "final":
                started = time.perf_counter()
                opened = open_review(ui, resolution, target)
                open_s = time.perf_counter() - started
                lease = opened["lease"]
                query = urllib.parse.urlencode({"lease": lease, "frame": opened["first_frame"]})
                path = "/api/review/video?" + query
            else:
                open_s = None
                path = "/api/stream?" + urllib.parse.urlencode({"t": str(target), "res": resolution})
            base = {"repetition": repetition, "target_s": target, "workdir": root.name, "open_s": open_s}
            first_timed = None
            for phase in ("primeiro_pedido", "revisita"):
                begin = time.perf_counter()
                try:
                    timed = _timed_request(ui, path, mode)
                except urllib.error.HTTPError as error:
                    samples.append({**base, "phase": phase, "elapsed_s": time.perf_counter() - begin,
                                    "error": {"status": error.code, "code": error.headers.get("X-Editor-Error")},
                                    "derived_files_before": before["files"], "derived_files": cache_stats(root)["files"]})
                    break
                stats = cache_stats(root)
                if phase == "primeiro_pedido":
                    first_timed = timed
                headers, resources = timed["headers"], timed["resources"]
                samples.append({**base, "phase": phase, "elapsed_s": timed["elapsed_s"], "bytes": timed["bytes"],
                    "sha256": timed["sha256"], "headers": headers, "packets": _probe_payload(root, timed["payload"]),
                    "frame_count": (int(headers["X-Editor-End-Frame"]) - int(headers["X-Editor-First-Frame"]))
                        if mode == "final" else None,
                    "resource_samples": resources.samples, "resource_error": resources.error,
                    "resources": resource_summary(resources.samples),
                    "derived_files_before": before["files"], "derived_files": stats["files"],
                    "derived_bytes": stats["bytes"],
                    "milestone": "janela_validada_completa" if mode == "final" else "primeiro_mdat_stream"})
                if mode == "final":
                    # A21: o relógio do cabeçalho, do primeiro byte e do primeiro fragmento, além do da resposta completa.
                    arrivals = timed["arrivals"]
                    fragment = first_fragment_end(timed["payload"])
                    samples[-1].update(headers_s=timed["headers_s"], first_byte_s=arrivals[0][0] if arrivals else None,
                        first_fragment_s=arrival_at(arrivals, fragment) if arrivals else None,
                        first_fragment_bytes=fragment, arrivals=[[round(wall, 6), received] for wall, received in arrivals])
            if mode == "final":
                cold = next(sample for sample in samples if sample["phase"] == "primeiro_pedido")
                if first_timed is None:
                    cold["proxy"] = {"scheduled": False, "skipped": "A janela fria foi recusada pelo servidor."}
                else:
                    def heartbeat() -> None:
                        ui.json("/api/review/heartbeat", {"lease": lease})
                    cold["proxy"] = wait_for_proxy(root, first_timed["start"], first_timed["elapsed_s"],
                                                   preload=preload_enabled(), heartbeat=heartbeat)
                samples.extend(case_audio(ui, root, lease, repetition, target))
        finally:
            if lease:
                ui.json("/api/review/close", {"lease": lease})
    return samples


def case_audio(ui: Interface, root: Path, lease: str, repetition: int, target: float) -> list[dict]:
    """P11: primeiro fragmento do áudio contínuo e, depois, sua taxa de entrega em múltiplos do tempo real."""
    query = urllib.parse.urlencode({"lease": lease, "t": str(target)})
    first_names = ("X-Editor-First-Frame", "X-Editor-Rate", "X-Editor-Codec",
                   "X-Editor-Priming-Samples", "X-Editor-Priming-Time-Base")
    start = time.perf_counter()
    with _ResourceSampler(ui.instance["pid"]) as resources:
        with _request(ui.opener, ui.base, "/api/review/audio?" + query) as response:
            headers = {name: response.headers.get(name) for name in first_names}
            buffer = io.BytesIO()
            audio_size = 0 if response.status == 204 else _first_fragment(response, buffer)
        elapsed = time.perf_counter() - start
    first = {"repetition": repetition, "target_s": target, "phase": "audio_continuo", "workdir": root.name,
             "elapsed_s": elapsed, "bytes": audio_size, "headers": headers,
             "packets": _probe_payload(root, buffer.getvalue()) if audio_size else None,
             "milestone": "primeiro_mdat_audio", "resource_samples": resources.samples,
             "resource_error": resources.error, "resources": resource_summary(resources.samples)}
    if not audio_size:
        return [first, {"repetition": repetition, "target_s": target, "phase": "audio_throughput", "workdir": root.name,
                        "silent": True}]
    payload, arrivals, stopped_by = bytearray(), [], "eof"
    start = time.perf_counter()
    with _ResourceSampler(ui.instance["pid"]) as resources:
        with _request(ui.opener, ui.base, "/api/review/audio?" + query) as response:
            header_s = time.perf_counter() - start
            while True:
                block = response.read1(65536)
                now = time.perf_counter() - start
                if not block:
                    break
                payload.extend(block)
                arrivals.append((now, len(payload)))
                if now >= AUDIO_WALL_LIMIT_S:
                    stopped_by = "wall"
                    break
                if len(payload) >= AUDIO_BYTES_LIMIT:
                    stopped_by = "bytes"
                    break
    packets = _probe_payload(root, _trim_to_boxes(bytes(payload)))["packets"]
    profile = delivery_profile([item for item in packets if "pos" in item and "size" in item], arrivals)
    return [first, {"repetition": repetition, "target_s": target, "phase": "audio_throughput", "workdir": root.name,
                    "header_s": header_s, "bytes": len(payload), "stopped_by": stopped_by, "profile": profile,
                    "resources": resource_summary(resources.samples), "resource_samples": resources.samples}]


def case_reopen_and_alteration(workdirs: Workdirs, document: dict, resolution: str = RESOLUTION) -> dict:
    """A6 e A5 no backend, num trabalho isolado novo.

    Serve a série de janelas (aquecimento), para a interface e a sobe de novo servindo a mesma série (A6: o que
    sobrevive à reabertura), e então altera o texto de uma camada e serve a série outra vez (A5: quantas janelas
    são recompostas). O cache persiste depois de parar (phase 9) e é chaveado pelo conteúdo de cada janela, então
    A6 mede o que sobrevive à reabertura e A5 conta só as janelas que a alteração recompõe; na linha de base da
    phase 8, que descartava o cache ao parar e o chaveava pelo plano inteiro, o mesmo protocolo recompunha todas.
    """
    root = workdirs.new()
    with workdirs.interface(root) as ui:
        opened = open_review(ui, resolution, 0)
        rate = Fraction(opened["rate_num"], opened["rate_den"])
        plan = choose_alteration(document, rate, opened["duration_s"])
        windows = plan["windows"]
        warm = serve_windows(ui, opened["lease"], rate, windows, [])
        ui.json("/api/review/close", {"lease": opened["lease"]})
        before_stop = cache_stats(root)
        ui.stop()
        after_stop = cache_stats(root)
        ui.start()
        at_restart = cache_stats(root)
        reopened = open_review(ui, resolution, 0)
        reopen = serve_windows(ui, reopened["lease"], rate, windows, [])
        reopen.update(cache_files_before_stop=before_stop, cache_files_after_stop=after_stop,
                      cache_files_at_restart=at_restart)
        before_change = cache_stats(root)
        previous = ui.plan["plan_sha256"]
        (root / "plan.json").write_text(json.dumps(plan["altered"], ensure_ascii=False), encoding="utf-8")
        wait_for_plan_change(ui, previous)
        try:
            ui.json("/api/review/close", {"lease": reopened["lease"]})
        except OSError:
            pass  # a versão antiga já pode ter sido invalidada pelo servidor
        changed_lease = open_review(ui, resolution, 0)
        alteration = serve_windows(ui, changed_lease["lease"], rate, windows, plan["changed"])
        alteration.update(expected_changed=plan["changed"], layer=plan["layer"], cache_before_change=before_change)
        ui.json("/api/review/close", {"lease": changed_lease["lease"]})
    return {"windows": windows, "warm": warm, "a6": reopen, "a5": alteration}


def _instrument(clock: StageClock) -> contextlib.ExitStack:
    """Instala, só neste processo, cronômetros nas etapas da janela; o código do produto não é alterado."""
    stack = contextlib.ExitStack()

    def timed(name: str, function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            with clock.stage(name):
                return function(*args, **kwargs)
        return wrapper

    for function in ("_review_video_clock", "_review_keyframe", "_review_first_source_pts"):
        stack.enter_context(mock.patch.object(live, function, timed("ffprobe_prepare", getattr(live, function))))
    stack.enter_context(mock.patch.object(live, "prepare_review_video", timed("prepare", live.prepare_review_video)))
    stack.enter_context(mock.patch.object(ui_review.ReviewManager, "_validate_video",
                                          staticmethod(timed("validate", ui_review.ReviewManager._validate_video))))
    stack.enter_context(mock.patch.object(ui_review, "sha256_file", timed("sha256", ui_review.sha256_file)))
    stack.enter_context(mock.patch.object(ui_review, "_record_owned", timed("register", ui_review._record_owned)))
    stack.enter_context(mock.patch.object(ui_review.ReviewManager, "_publish_owned",
                                          timed("publish", ui_review.ReviewManager._publish_owned)))
    original_start, original_release = ui_playback.ProcessSlots.start, ui_playback.ProcessSlots.release

    @functools.wraps(original_start)
    def start(self, kind, arguments, **options):
        """O estágio `encode` vai da criação do FFmpeg da janela até a liberação da vaga dele."""
        opened = kind.startswith("review-video-") and clock.open("encode")
        try:
            return original_start(self, kind, arguments, **options)
        except BaseException:
            if opened:
                clock.close("encode")
            raise

    @functools.wraps(original_release)
    def release(self, kind, process):
        try:
            return original_release(self, kind, process)
        finally:
            if kind.startswith("review-video-") and clock.is_open("encode"):
                clock.close("encode")

    stack.enter_context(mock.patch.object(ui_playback.ProcessSlots, "start", start))
    stack.enter_context(mock.patch.object(ui_playback.ProcessSlots, "release", release))
    return stack


STAGES = ("prepare", "ffprobe_prepare", "encode", "validate", "sha256", "publish", "register")
"""Estágios cronometrados dentro de `ReviewManager.video`; `serve` é a entrega, medida à parte."""


def case_window_cost(workdirs: Workdirs, resolution: str = RESOLUTION) -> dict:
    """P12: custo fixo por janela (ffprobe, validação, SHA-256, publicação) separado do encode.

    Roda o `ReviewManager` real neste processo, sem servidor, com cronômetros por etapa, numa série de janelas
    num trabalho isolado novo. O proxy automático em segundo plano segue como no produto e compete por CPU, como
    na reprodução real. `fixed_s` é tudo que `video()` gasta fora do FFmpeg da janela.
    """
    root = workdirs.new()
    snapshot = ui_state.PlanState(root)._validate()
    manager = ui_review.ReviewManager(root, current=lambda: snapshot)
    store = ui_sessions.SessionStore()
    session = store.open()
    rate = live.review_frame_rate(snapshot.document, snapshot.validation)
    opened = manager.open(session, snapshot, resolution, 0)
    lease = manager.get(session, opened["lease"])
    clock = StageClock()
    windows = []
    try:
        with _instrument(clock):
            for window in cost_windows(rate, snapshot.duration_s):
                first = math.floor(window * REVIEW_WINDOW_SECONDS * rate)
                cached = len(windows)
                clock.reset()
                started = time.perf_counter()
                try:
                    path, _, end, _, hit, _ = manager.video(lease, first)
                except CliError as error:
                    # O produto recusou a janela (validação do vídeo): é comportamento da linha de base, não falha da medição.
                    windows.append({"window": window, "order": cached, "error": error.code,
                                    "total_s": time.perf_counter() - started,
                                    "stages_s_partial": {name: clock.totals.get(name, 0.0) for name in STAGES}})
                    clock.unwind()
                    continue
                total = time.perf_counter() - started
                stages = {name: clock.totals.get(name, 0.0) for name in STAGES}
                calls = dict(clock.calls)
                clock.reset()
                started = time.perf_counter()
                with manager.open_video(lease, path) as (source, _):
                    source.read()
                serve = time.perf_counter() - started
                other = total - sum(stages.values())
                windows.append({"window": window, "order": cached, "frames": end - first, "hit": hit, "total_s": total,
                    "stages_s": {**stages, "serve": serve}, "other_s": other, "fixed_s": total - stages["encode"],
                    "fixed_share": (total - stages["encode"]) / total if total else None,
                    "serve_sha256_s": clock.totals.get("sha256", 0.0),
                    "ffprobe_calls": calls.get("ffprobe_prepare", 0) + calls.get("validate", 0)})
    finally:
        manager.close(session, opened["lease"])
        session.slots.terminate_all()
    served = [item for item in windows if "error" not in item]
    shares = [item["fixed_share"] for item in served if item["fixed_share"] is not None]
    medians = {name: statistics.median(item["stages_s"][name] for item in served) if served else None
               for name in (*STAGES, "serve")}
    return {"windows": windows, "failed_windows": [item["window"] for item in windows if "error" in item],
            "stage_median_s": medians,
            "total_median_s": statistics.median(item["total_s"] for item in served) if served else None,
            "fixed_median_s": statistics.median(item["fixed_s"] for item in served) if served else None,
            "fixed_share_median": statistics.median(shares) if shares else None,
            "fixed_share_dominates": bool(shares) and statistics.median(shares) > .5,
            "note": "Executado neste processo com cronômetros nas etapas; proxy automático de fundo compete por CPU."}


def measure(original: Path, root: Path, mode: str, reps: int, *,
            targets: tuple[float, ...] = DEFAULT_TARGETS, label: str | None = None, pcm_seconds: int = 11,
            resolution: str = RESOLUTION, first_repetition: int = 0, cases: tuple[str, ...] = CASES,
            force_cpu: bool = False) -> dict:
    """Executa os casos de backend, sempre com o frio definido por trabalho isolado novo, sem confundir
    duração de backend com quadro apresentado.

    `baseline` mede o stream legado da Phase 7; `final` mede a revisão por janelas (A2, A3, A5, A6, áudio e custo
    por janela). Cada caso frio roda num trabalho novo, então o protocolo vale igual depois da persistência do
    cache. Repetições são intercaladas: cada repetição percorre todos os casos antes da seguinte.

    `force_cpu` (só do modo `final`) roda cada interface do caso frio e da reabertura neste processo com a GPU
    declarada ausente (`InProcessInterface`), e o custo por janela também (`detect_gpu` falso): é a medição "CPU
    forçada" do passo 4, sem opção no produto. O resultado traz o estado da GPU antes e depois de cada repetição.
    """
    started_at = datetime.now().astimezone().isoformat()
    disk_before = shutil.disk_usage(root.parent)
    document = isolated_plan(original)
    identity_before = original_identity(original)
    sources_before = sources_identity(document)
    if force_cpu and mode == "browser":
        raise ValueError("A CPU forçada vale para o modo final.")
    workdirs = Workdirs(root, document, force_cpu=force_cpu)
    samples: list[dict] = []
    repetitions: list[dict] = []
    gpu_start = gpu_snapshot()
    background_start = system_cpu_load(BACKGROUND_SAMPLE_S)
    for repetition in range(first_repetition, first_repetition + reps):
        record: dict = {"repetition": repetition, "background_cpu": system_cpu_load(BACKGROUND_SAMPLE_S),
                        "gpu_before": gpu_snapshot()}
        for target in targets if mode == "baseline" or "first" in cases else ():
            samples.extend(case_first_window(workdirs, mode, repetition, target, resolution))
        if mode == "final" and "reopen" in cases:
            record.update(case_reopen_and_alteration(workdirs, document, resolution))
        if mode == "final" and "cost" in cases:
            with (mock.patch.object(ui_review, "detect_gpu", lambda: False) if force_cpu else contextlib.nullcontext()):
                record["window_cost"] = case_window_cost(workdirs, resolution)
        record["gpu_after"] = gpu_snapshot()
        repetitions.append(record)
    # A referência é produzida depois de encerrar todos os servidores: uma carga intensiva por vez.
    references = [pcm_reference(workdirs.new(), target, seconds=pcm_seconds) for target in targets] if mode == "final" and "pcm" in cases else []
    background_end = system_cpu_load(BACKGROUND_SAMPLE_S)
    package = Path(editor.__file__).resolve()
    version = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=package.parents[2],
                             capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    code_files = [package.parent / "render" / "live.py", package.parent / "render" / "ffmpeg_graph.py",
                  package.parent / "ui" / "server.py", package.parent / "ui" / "static" / "player.js",
                  package.parent / "ui" / "review.py", package.parent / "render" / "proxy.py"]
    identity_after = original_identity(original)
    sources_after = sources_identity(document)
    return {"protocol": "review-backend-v2", "label": label, "mode": mode, "resolution": resolution,
        "preload": {"enabled": preload_enabled(), "env_value": os.environ.get(PRELOAD_ENV)},
        "repetitions_requested": reps,
        "targets_s": list(targets), "cases": list(cases), "repetitions": repetitions,
        "protocol_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "head": version, "package_path": str(package),
        "code_sha256": {str(path.relative_to(package.parent)): hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in code_files if path.exists()},
        "integrity": {"original_unchanged": identity_before == identity_after,
                      "sources_unchanged": sources_before == sources_after,
                      "original_before": identity_before, "original_after": identity_after},
        "sources_before": sources_before, "sources_after": sources_after,
        "started_at": started_at, "logical_cpus": os.cpu_count(), "background_cpu_start": background_start,
        "background_cpu_end": background_end, "gpu": {"forced_cpu": force_cpu, "before": gpu_start,
                                                      "after": gpu_snapshot()}, "disk_before": list(disk_before),
        "disk_after": list(shutil.disk_usage(root.parent)),
        "python": sys.version, "platform": platform.platform(), "samples": samples, "pcm_reference": references,
        "limitations": ["Marcos de stream e janela são diferentes; não representam quadro visível.",
                        "Frio é um trabalho isolado novo por caso; o cache do sistema operacional e dos discos das fontes não é esvaziado.",
                        "hit pode representar espera por job existente, não prova isolada de ausência de recomposição.",
                        "CPU e memória são amostras de processos vivos; processos muito curtos podem não aparecer.",
                        "O custo por janela roda neste processo, sem servidor, com cronômetros nas etapas; o proxy automático de fundo compete por CPU como no produto.",
                        "A carga de fundo é do sistema inteiro, medida com a interface parada; a máquina é compartilhada."]}


def _redact(text: str, token: str | None) -> str:
    """Remove token e parâmetros `token=` de qualquer texto que a medição guarde."""
    if token:
        text = text.replace(token, "[redacted]")
    return re.sub(r"([?&]token=)[^&\s\"']+", r"\1[redacted]", text)


def run_driver(node: str, driver: Path, ui: Interface, phase: str, speed: float, repetition: int, episode: str,
               raw_dir: Path, timeout_s: float, resolution: str = RESOLUTION) -> dict:
    """Roda uma fase do navegador com a interface do trabalho viva e registra o cache antes e depois dela.

    O driver é um script Node externo ao repositório (a ferramenta Playwright da P6) que lê o registro da
    instância no trabalho isolado; ele grava o JSON bruto em `--out` e encerra o navegador que abriu.
    """
    out = raw_dir / f"{episode}-{speed:g}x-rep{repetition}-{phase}.json"
    registry = ui.root / ".tmp" / "ui-instance.json"
    try:
        token = json.loads(registry.read_text(encoding="utf-8")).get("token")
    except (OSError, ValueError):
        token = None
    entry: dict = {"phase": phase, "raw_path": str(out), "cache_files_at_start": cache_stats(ui.root)}
    command = [node, str(driver), "--workdir", str(ui.root), "--phase", phase, "--speed", f"{speed:g}",
               "--rep", str(repetition), "--episode", episode, "--out", str(out), "--shots", str(raw_dir),
               "--resolution", resolution]
    started = time.perf_counter()
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=timeout_s)
        entry.update(returncode=result.returncode, stderr_tail=_redact(result.stderr[-2000:], token))
    except subprocess.TimeoutExpired:
        entry.update(returncode=None, timeout=True)
    entry["elapsed_s"] = time.perf_counter() - started
    entry["cache_files_before_stop"] = cache_stats(ui.root)
    if out.is_file():
        data = out.read_bytes()
        entry["raw_sha256"] = hashlib.sha256(data).hexdigest()
        raw = json.loads(data)
        entry["summary"] = raw.get("summary")
        if len(data) < 65536:
            entry["raw"] = raw
    return entry


def measure_browser(original: Path, root: Path, reps: int, speeds: tuple[float, ...], driver: Path, *,
                    node: str | None = None, label: str | None = None, episode: str | None = None,
                    raw_dir: Path | None = None, timeout_s: float = 1800.0, resolution: str = RESOLUTION,
                    first_repetition: int = 0) -> dict:
    """A1 a A4 e A6 no navegador real: uma cadeia por repetição e velocidade, num trabalho isolado novo.

    Cada cadeia sobe a interface, roda a fase `chain` (primeiro quadro, 60 s contínuos, busca em ponto não
    preparado e buscas repetidas), para a interface, sobe de novo e roda a fase `reopen`, e então encerra por
    `ui stop`. As velocidades são intercaladas dentro de cada repetição. O driver Node é externo ao repositório.
    """
    node = node or shutil.which("node")
    driver = Path(os.path.abspath(driver))
    if node is None or not driver.is_file():
        raise ValueError("O driver do navegador e o Node são necessários.")
    started_at = datetime.now().astimezone().isoformat()
    document = isolated_plan(original)
    identity_before = original_identity(original)
    sources_before = sources_identity(document)
    episode = episode or (original.parent.name if original.name == "montagem" else original.name)
    raw_dir = raw_dir or (root / "raw")
    raw_dir.mkdir(parents=True, exist_ok=True)
    workdirs = Workdirs(root, document)
    background_start = system_cpu_load(BACKGROUND_SAMPLE_S)
    repetitions = []
    for repetition in range(first_repetition, first_repetition + reps):
        record: dict = {"repetition": repetition, "background_cpu": system_cpu_load(BACKGROUND_SAMPLE_S), "chains": []}
        for speed in speeds:
            workdir = workdirs.new()
            chain: dict = {"speed": speed, "workdir": workdir.name, "phases": []}
            ui = Interface(workdir)
            try:
                for phase in ("chain", "reopen"):
                    ui.start()
                    entry = run_driver(node, driver, ui, phase, speed, repetition, episode, raw_dir, timeout_s, resolution)
                    ui.stop()
                    entry["cache_files_after_stop"] = cache_stats(workdir)
                    chain["phases"].append(entry)
            finally:
                ui.stop()
            record["chains"].append(chain)
        repetitions.append(record)
    package = Path(editor.__file__).resolve()
    version = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=package.parents[2],
                             capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    identity_after = original_identity(original)
    sources_after = sources_identity(document)
    return {"protocol": "review-browser-v1", "label": label, "episode": episode, "resolution": resolution, "speeds": list(speeds),
        "preload": {"enabled": preload_enabled(), "env_value": os.environ.get(PRELOAD_ENV)},
        "repetitions_requested": reps, "repetitions": repetitions,
        "protocol_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "probe_sha256": hashlib.sha256((Path(__file__).parent / "bench_review_browser.js").read_bytes()).hexdigest(),
        "driver": str(driver), "driver_sha256": hashlib.sha256(driver.read_bytes()).hexdigest(), "head": version,
        "integrity": {"original_unchanged": identity_before == identity_after,
                      "sources_unchanged": sources_before == sources_after,
                      "original_before": identity_before, "original_after": identity_after},
        "sources_before": sources_before, "sources_after": sources_after, "started_at": started_at,
        "logical_cpus": os.cpu_count(), "background_cpu_start": background_start,
        "background_cpu_end": system_cpu_load(BACKGROUND_SAMPLE_S), "python": sys.version, "platform": platform.platform(),
        "limitations": ["Chrome real e janela visível; o áudio sai por MediaElementSource e ganho zero, sem captura de PCM.",
                        "A velocidade é definida pela instrumentação (`defaultPlaybackRate` e `playbackRate`); o produto não tem o controle.",
                        "Frio é um trabalho isolado novo por cadeia; o cache do sistema operacional e dos discos das fontes não é esvaziado.",
                        "A máquina é compartilhada: a carga de fundo foi anotada antes de cada repetição."]}


def _numbers(text: str, cast, *, allow_zero: bool) -> tuple:
    """Lista separada por vírgulas da linha de comando, validada na borda (instantes aceitam zero)."""
    try:
        values = tuple(cast(item) for item in text.split(",") if item.strip())
    except ValueError as error:
        raise ValueError("Lista numérica inválida.") from error
    if not values or any(value < 0 or (value == 0 and not allow_zero) or not math.isfinite(value) for value in values):
        raise ValueError("A lista deve ter valores finitos e positivos.")
    return values


def main(argv: list[str] | None = None) -> int:
    """Valida caminhos antes de gravar e conserva resultados separados por execução."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, type=Path, help="Trabalho original, somente leitura")
    parser.add_argument("--output", required=True, type=Path, help="JSON novo, fora do trabalho original")
    parser.add_argument("--mode", choices=("baseline", "final", "browser"), default="final")
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--first-rep", type=int, default=0,
                        help="Índice da primeira repetição, para rodar uma por invocação e manter a numeração")
    parser.add_argument("--targets", default=",".join(str(item) for item in DEFAULT_TARGETS),
                        help="Instantes de A2 e A3, em segundos, separados por vírgula")
    parser.add_argument("--speeds", default="1,1.5,2", help="Velocidades do modo browser")
    parser.add_argument("--driver", type=Path, help="Script Node do navegador (modo browser)")
    parser.add_argument("--episode", help="Nome do episódio nos arquivos brutos (modo browser)")
    parser.add_argument("--label", help="Rótulo gravado no JSON, como baseline-pre-fase-9")
    parser.add_argument("--cases", default=",".join(CASES),
                        help="Casos do modo final, separados por vírgula: first, reopen, cost e pcm")
    parser.add_argument("--resolution", choices=("full", "1/2", "1/3", "1/4"), default=RESOLUTION,
                        help="Resolução da revisão; o padrão é a da interface")
    parser.add_argument("--force-cpu", action="store_true",
                        help="Modo final: roda o servidor neste processo com a GPU declarada ausente (só desta bench)")
    args = parser.parse_args(argv)
    if args.reps < 1:
        parser.error("--reps deve ser positivo")
    if args.mode == "browser" and args.driver is None:
        parser.error("--driver é obrigatório no modo browser")
    if args.force_cpu and args.mode != "final":
        parser.error("--force-cpu vale só para o modo final")
    try:
        targets = _numbers(args.targets, float, allow_zero=True)
        speeds = _numbers(args.speeds, float, allow_zero=False)
        cases = tuple(item for item in args.cases.split(",") if item)
        if not cases or any(item not in CASES for item in cases):
            raise ValueError("Caso desconhecido.")
        original, output = validate_paths(args.workdir, args.output)
        isolated_plan(original)  # todas as referências são validadas antes da primeira escrita
        destinations = {target: output.with_name(f"{output.stem}-pcm-{target:g}.f32le") for target in targets}
        if args.mode == "final" and "pcm" in cases and any(os.path.lexists(path) for path in destinations.values()):
            raise ValueError("A referência PCM já existe.")
        raw_dir = output.with_name(f"{output.stem}-raw")
        if args.mode == "browser" and os.path.lexists(raw_dir):
            raise ValueError("A pasta dos dados brutos já existe.")
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="tmp-review-bench-", dir=output.parent) as tmp:
            work = Path(tmp) / "work"
            if args.mode == "browser":
                result = measure_browser(original, work, args.reps, speeds, args.driver, label=args.label,
                                         episode=args.episode, raw_dir=raw_dir, resolution=args.resolution,
                                         first_repetition=args.first_rep)
            else:
                result = measure(original, work, args.mode, args.reps, targets=targets, label=args.label,
                                 resolution=args.resolution, first_repetition=args.first_rep, cases=cases,
                                 force_cpu=args.force_cpu)
                for record in result["pcm_reference"]:
                    if record.get("silent"):
                        continue
                    destination = destinations[record["target_s"]]
                    with Path(record["path"]).open("rb") as source, destination.open("xb") as target:
                        shutil.copyfileobj(source, target)
                    record["path"] = str(destination)
        with output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        if not (result["integrity"]["original_unchanged"] and result["integrity"]["sources_unchanged"]):
            print("O trabalho original ou uma fonte mudou durante a medição; o resultado não vale.", file=sys.stderr)
            return 1
    except (CliError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("Benchmark não concluído; confira os caminhos, o plano e as dependências locais.", file=sys.stderr)
        # O diagnóstico completo vai para um arquivo ao lado da saída esperada: o texto público segue sem detalhe,
        # e o rastro traz só arquivos do código, nunca token (que não trafega em argumento nem em URL).
        try:
            args.output.with_name(args.output.stem + "-erro.txt").write_text(
                _redact("".join(traceback.format_exception(error)), None), encoding="utf-8")
        except OSError:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
