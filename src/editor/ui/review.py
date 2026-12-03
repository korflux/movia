"""Recursos da revisão: vínculos por página, janelas de vídeo em cache persistente e áudio contínuo.

Os identificadores recebidos do navegador são opacos. Os caminhos são construídos aqui,
e um arquivo só é publicado após a contagem de quadros decodificados pelo FFprobe.

Cache persistente (phase 9, passo 3; substitui a retenção até o último vínculo da phase 8): janelas e proxies
automáticos ficam em `.tmp/.review-cache` e sobrevivem ao fechamento das páginas e ao `ui stop`.
- A janela é indexada pelo conteúdo (`live.review_window_key`), não pela sessão nem pela versão do plano:
  alterar o plano refaz só as janelas cujo conteúdo mudou, e reabrir serve do disco o que ainda vale. O proxy
  automático é indexado por `(caminho, tamanho, mtime_ns)` da fonte. Fonte alterada muda a chave, então o
  derivado antigo nunca é servido para ela; derivado com checksum divergente nunca é servido e é refeito.
- O manifesto (`.manifest.json`) é a única fonte do índice e da propriedade: cada arquivo publicado leva a chave,
  o codec e o checksum, e o servidor novo o relê em `_adopt_persisted`. O marcador `.owner` é de formato 2; o
  cache da phase 8 (formato 1) nunca é adotado: é descartado pelo mesmo caminho seguro da limpeza ou, se algo
  nele não puder ser provado como próprio, recusado com erro seguro.
- `.part` deixado por encerramento forçado (o `taskkill /F` do `ui stop` não roda os `finally`) é apagado na
  reabertura, só com a identidade registrada, e nunca é servido: só o que passou na validação é publicado.
  A publicação renomeia o `.part` (`_publish_owned`), sem segundo nome: a queda no meio deixa só o `.part` ou o
  destino ainda sem registro, e a reabertura descarta um e outro pela identidade registrada do `.part`.
- A numeração de arquivo do volume (`st_dev`/`st_ino`) prova que o arquivo é o que o job criou; entre
  reinícios o índice não depende dela: identidade divergente com o checksum íntegro é atualizada, e divergente
  com checksum diferente fica em quarentena (nem servido nem apagado).
- Quarentena (phase 9, passo 3b): entrada cuja identidade divergiu ou que deixou de ser arquivo regular sai do
  manifesto e o arquivo fica no disco, sem ser servido nem apagado. Isso vale em qualquer momento, não só na
  adoção: `protect_validated_sources`, que a vigia do plano chama antes de publicar cada versão e que toda
  exclusão chama, faz a quarentena em vez de levantar, então uma entrada duvidosa nunca impede a publicação do
  plano nem a exclusão das outras. Cada exclusão continua provando a identidade do arquivo que apaga.
- O áudio contínuo do episódio inteiro TAMBÉM é derivado do cache (passo 8b, P21, que substitui em parte a P11): o normalizador e o
  limiter dependem do histórico desde a origem, por isso é uma passada só desde 0, indexada pela chave do que afeta o áudio
  (`live.review_audio_key`, o vídeo não a muda) e entregue do disco a partir de qualquer ponto (seção abaixo).
- Nada é apagado ao fechar a última página, ao parar o servidor nem ao mudar o plano. O descarte é só de derivado
  corrompido, do que passa do teto por trabalho (passo 6, abaixo), do que a pressão de disco exige
  (`_evict_inactive`) e da limpeza explícita `ui clean` (passo 7, abaixo).

Planos por página (phase 12, A1, A3, A11 e A14): o vínculo (`Lease.plan`) guarda o plano que a página exibe, `None` para a
raiz (a 2.3.0) ou o nome em `plans/`. A versão vigente que o vínculo confere (`require_current`), as que o cache protege no
teto e na pressão (`_displayed`), as que o cancelamento por versão antiga preserva (`invalidate_stale`) e a que a pré-carga
atende (`_preload_target`) são as do plano de cada vínculo, fornecidas ao gerenciador por `current` (raiz) e `current_of`
(`plans/`). A raiz só é protegida e pré-carregada enquanto uma página a exibe; o cache é por conteúdo, então planos com o mesmo
conteúdo compartilham arquivos. A fonte de qualquer plano continua protegida contra descarte pela união de todos os planos em
disco e dos vínculos vivos (`_guard_unlink`), seja qual for o plano exibido.

Áudio contínuo persistido (phase 9, passo 8b; A3, A5, A6 e A19):
- Medido no S04E41 (441 s): voltar a um trecho já tocado levava 1,8 a 2,1 s até o primeiro quadro porque o vídeo vinha do cache
  em ~50 ms mas o áudio era refeito pelo FFmpeg a partir do cursor a cada busca (~1,8 s só para o cabeçalho). A pré-carga agora
  codifica o áudio do episódio inteiro numa passada desde a origem (`_build_audio`: o mesmo grafo e o mesmo normalizador e limiter da
  full, um priming só) e o grava em `<id>.m4a`, kind `audio` do manifesto, com a chave de conteúdo, o codec MSE e o priming.
- Custo: ~45 s num episódio de 441 s (FFmpeg medido, normalizador e AAC sequenciais), por isso é um job de fundo (segunda vaga de
  fundo, logo depois da janela mais perto do cursor e antes dos proxies: `_preload_pass`), recolhível pelo cursor, que então o refaz
  do início, e cancelado quando a última página sai. Ele vale pela chave, não pela versão: editar só o vídeo não o cancela nem o refaz.
- Segue as regras das janelas: posse e manifesto (`_valid_entry`, `_adopt_persisted`), checksum conferido antes de servir
  (`open_audio`), publicação atômica depois da validação (`scan_audio_fragments`, `audio_codec`), quarentena, cessão, teto
  (`_enforce_ceiling`: grupos `unused_audio` e `displayed_audio`), `ui clean` (`_clean_tree` já aceita o nome `.m4a`) e proteção
  do que está sendo lido (`_active_paths`). O áudio da versão exibida nunca sai pelo teto.
- `open_audio` entrega do disco o corpo `inicialização + fragmentos desde o que cobre o cursor, com um pacote de pré-roll`
  (`AudioIndex.start_for`), sem FFmpeg; enquanto o arquivo não está pronto ou se não se prova íntegro vale o fluxo do cursor
  (`server._serve_review_audio`, P11).

Teto por trabalho e descarte (phase 9, passo 6; A8 e A9):
- `limits.REVIEW_CACHE_CEILING_BYTES` (30 GiB) limita o que `.tmp/.review-cache` ocupa, contando todo arquivo regular
  da árvore (`_cache_bytes`): publicados, `.part` em preparo e a quarentena, que ocupa o disco do trabalho mas nunca é
  apagada. Cada derivado publicado chama `_enforce_ceiling`, que só age acima do teto e descarta na ordem da decisão 5
  da spec (`CEILING_DISCARD_ORDER`): janelas que nenhuma versão exibida usa, das menos usadas recentemente para as mais,
  depois o áudio contínuo que nenhuma versão exibida usa (passo 8b) e depois proxies cuja fonte nenhuma versão exibida usa. "Versão exibida" é a de cada vínculo vivo e a vigente do plano
  na resolução dele (`_displayed`): nada disso sai pelo teto, nem o que um render ou um envio está lendo, nem o
  derivado recém-publicado. Se só sobra o que a versão exibida usa o cache fica acima do teto (a pressão de disco
  continua sendo a barreira real); o descarte nunca derruba a publicação.
- Pressão de disco (`_evict_inactive`, chamado quando uma escrita falha por falta de espaço) é mais agressiva: sem o que
  nenhuma versão usa ela também descarta as janelas da versão exibida e, por último, proxies, ainda sem tocar no que está
  sendo lido (`PRESSURE_DISCARD_ORDER`). Em ambos o descarte tenta o próximo candidato quando um é recusado (cedido como
  fonte do plano, quarentena, alias físico): `_evict_one`. Sem nenhum descartável a escrita para com o erro seguro de
  falta de espaço e nada parcial é publicado.
- A janela que `video()` devolve com `hold=True` (o servidor, que a abre logo depois por `open_video`) fica marcada como
  servida por `SERVED_WINDOW_GRACE_S`, na mesma passagem pela trava em que foi escolhida ou publicada (`_pin_served`), e
  nenhum descarte a leva antes de `open_video` a marcar como lida e encerrar a marca; a entrega progressiva (que não abre
  a janela depois), a pré-carga e o chamador direto não pedem `hold` e não marcam.
- A cessão de um derivado como fonte do plano termina quando o plano deixa de usá-lo (`protect_validated_sources` solta a
  marca, e só com o plano em disco legível e sem o arquivo; `cleanup_review` ignora a marca velha nas mesmas condições).

Limpeza explícita (phase 9, passo 7; A10 a A12): `ui clean` (`instance.clean_ui`) chama `clean_review_cache`, que apaga só
o conteúdo próprio de `.tmp/.review-cache` e devolve o que apagou (arquivos, bytes e preservados, sem caminho).
- O núcleo é um só, `_clean_tree`, e todas as provas vêm antes de qualquer exclusão: `plans/` linkado, irregular ou com mais
  de 100 planos (até sem cache); link, junction ou reparse point em qualquer componente (inclusive acima do cache), alias
  físico, subpasta, fonte de qualquer plano (a raiz e `plans/<nome>/`) dentro do cache, marcador ou inventário que não se
  provam próprios e nome fora do formato recusam a árvore inteira com `CacheCleanRefused` (`plans_unsafe`, `unsafe` ou
  `not_owned`, sem caminho), e nada é apagado. Fonte, plano, `plans/`, aprovação, preview, full e `proxy/` nunca entram.
  Plano ilegível não bloqueia: o que não tem identidade provada fica e o plano entra em `unreadable_plans` no relatório.
- `cleanup_review` é o mesmo núcleo no modo estrito, que recusa qualquer arquivo sem entrada no manifesto e converte a recusa
  em `PLAYBACK_FAILED` (o descarte do cache da phase 8 na abertura). `clean_review_cache` é o modo do `ui clean`: arquivo em
  quarentena (nome do cache, regular, sem alias, fora do manifesto ou com a identidade trocada) não é provadamente próprio,
  então nunca é apagado, mas também não impede a limpeza do resto: fica no disco, conta como preservado e o cache continua
  aceito (marcador mantido). O `.manifest-*.tmp` que o encerramento forçado deixa é nosso pelo nome e sai, como na adoção.
- Só roda com a interface parada: quem garante é `instance.clean_ui` (instância que responde pela porta ou posse do servidor com
  outro processo, e a trava de ciclo de vida), não este módulo.

Entrega progressiva e GPU (phase 9, passo 4; A19 e A21):
- A janela do cursor sai para o navegador enquanto o FFmpeg codifica (`ReviewManager.video(..., sink=)`): os
  cabeçalhos HTTP e o codec MSE esperam o segmento de inicialização e o primeiro fragmento completo
  (`read_video_head`, `video_codec`), e a validação, o SHA-256 e a publicação no cache vêm depois do fim do FFmpeg.
  Nunca se publica nem se serve do cache o que não passou na validação; falha depois do primeiro envio interrompe a
  resposta (sem o terminador `chunked`) e o navegador descarta o trecho e pede de novo. Cache, adoção de job alheio e
  antecipação seguem entregando o arquivo inteiro e validado.
- GPU quando disponível, sem opção nova no produto: `detect_gpu` roda uma vez por gerenciador (`_gpu_usable`); a janela
  lê os originais pelo NVDEC onde `live.review_decode_accel` prova a igualdade com a CPU e o proxy automático usa NVDEC,
  `scale_cuda` e NVENC. Falha de GPU por conta própria refaz em CPU (a janela, invisivelmente antes do primeiro envio; o
  proxy, também quando reprovado na verificação) e põe a GPU em pausa por `GPU_COOLDOWN_S`. Sem GPU, CPU direto e sem erro.

Vagas de FFmpeg (phase 9, A4): o teto de três processos por sessão é de `playback.ProcessSlots`; aqui fica a
política de quem espera por ele.
- O preparo de fundo (janela adiantada e proxy automático) sem vaga espera na fila, sem erro para o navegador,
  e nunca toma a vaga de quem espera pelo cursor (`_cursor_waiters`). O recolhido pelo cursor volta à fila.
- O trecho do cursor (e o áudio) recolhe um secundário; sem secundário a recolher espera até
  `FOREGROUND_SLOT_WAIT_S` pela vaga que um processo encerrando está prestes a devolver.
- Pedido que o navegador abandonou (conexão fechada, conferida por `abandoned` enquanto a janela é preparada)
  deixa de contar como interessado: sem outro interessado o FFmpeg é encerrado e a vaga volta. A espera nunca
  segura a trava do manager (`_start_when_free`).

Pré-carga do episódio (phase 9, passo 5; A2, A3 e A18):
- Com `preload=True` (o servidor sempre liga; o gerenciador usado direto não) uma thread por trabalho
  (`_preload_loop`) prepara em segundo plano as janelas do episódio inteiro, o áudio contínuo dele (passo 8b) e os proxies
  automáticos, enquanto houver
  uma página aberta na versão vigente. Sem página (`close`, expiração ou `ui stop`) ela fica parada: nada é preparado
  para quem não está olhando.
- A fila é reordenada a cada passada em volta do cursor da página (`Lease.cursor`, que o navegador informa nas
  consultas de `status` e que cada pedido de janela do cursor também move): a janela do cursor, as seguintes
  (`PRELOAD_AHEAD_WINDOWS`), as anteriores próximas (`PRELOAD_BEHIND_WINDOWS`) e o resto, primeiro o que vem depois,
  depois o que vem antes (`preload_order`). Janela já pronta (chave de conteúdo no cache) é pulada, então mover a
  agulha nunca refaz o que existe, e plano alterado refaz só as janelas cujo conteúdo mudou. A janela do próprio
  cursor fica para o pedido do navegador durante `PRELOAD_CURSOR_GRACE_S` depois que o cursor muda: só o pedido do
  cursor a entrega em fragmentos enquanto codifica (passo 4), e um job de fundo na frente dele só o faria esperar.
- Cada janela é pedida como `priority="ahead"` pela própria `video`: é preparo de fundo, nunca toma a vaga do cursor, o
  cursor que a pedir depois a adota (`promote`) e o FFmpeg dela volta à prioridade normal. O preparo de fundo inteiro
  (janelas, áudio contínuo e proxies) fica em `PRELOAD_BACKGROUND_SLOTS` vagas (uma sempre livre para o cursor): a primeira é
  de uma janela, a seguinte é do áudio contínuo enquanto ele não está pronto (`_schedule_audio`), os proxies ocupam a vaga
  depois dele na ordem em que as fontes são usadas a partir do cursor (`_schedule_proxy`) e janelas ocupam o que sobrar. Job de pré-carga que a nova ordem deixou longe do cursor, com a vaga cheia e uma janela
  melhor esperando, é cancelado (`_drop_preload`) e volta à fila quando chegar a vez dele. Entre os que esperam vaga, a
  janela de posição melhor leva a vaga primeiro (`_start_when_free`, `rank`), mesmo que outra esperasse há mais tempo.
- `status` (rota `GET /api/review/status`) entrega ao navegador as regiões já prontas no cache para a versão e a
  resolução do vínculo, e é por onde o cursor chega ao servidor sem que haja pedido de janela (busca numa região já
  em memória, ou reprodução).
"""
from __future__ import annotations

import bisect
from contextlib import ExitStack, contextmanager
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from dataclasses import dataclass, field
import errno
import fnmatch
from fractions import Fraction
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import tempfile
import threading
import time

from .. import process
from ..contracts import CliError, EXIT_CODES
from .. import dependencies
from ..dependencies import has_reparse_ancestor, is_regular_path, is_windows, resolve_executable
from ..integrity.hashes import sha256_file
from ..render import live, loudness, proxy
from ..render.windows import TimeWindow, remaining_reads
from ..plan.validation import WorkdirPlans, _declared_sources, _read_plan, read_workdir_plans
from ..workdir import PreviewLayout, _ensure_directory, _validate_regular_tree
from . import playback
from .limits import (
    FAILURE_LOG_REPEAT_S,
    MANIFEST_LOCK_SUFFIX,
    MANIFEST_LOCK_WAIT_S,
    MANIFEST_REPLACE_ATTEMPTS,
    MANIFEST_REPLACE_DELAY_S,
    PRELOAD_AHEAD_WINDOWS,
    PRELOAD_BACKGROUND_SLOTS,
    PRELOAD_BEHIND_WINDOWS,
    PRELOAD_CURSOR_GRACE_S,
    PRELOAD_IDLE_TICK_S,
    PRELOAD_RETRY_S,
    PRELOAD_TICK_S,
    REVIEW_AUDIO_PREROLL_PACKETS,
    REVIEW_CACHE_CEILING_BYTES,
    SESSION_ACTIVE_S,
)
from .sessions import Session
from .state import PlanSnapshot


CACHE_DIRECTORY = ".review-cache"
"""Árvore exclusiva e descartável (apagá-la é sempre seguro), persistente entre aberturas e separada do proxy explícito da CLI."""
REVIEW_WINDOW_SECONDS = 5
"""Duração nominal das janelas, ajustada à grade racional de quadros na borda."""
_MARKER = b"MovIA temporary review cache v2\n"
_LEGACY_MARKERS = (b"MovIA temporary review cache v1\n",)
"""Marcadores de formatos anteriores: reconhecidos só para descartar a árvore pelo caminho seguro, nunca adotados."""
_MANIFEST = ".manifest.json"
_MANIFEST_LEFTOVER = ".manifest-*.tmp"
"""Nome (padrão) do temporário que `_write_owned_manifest` cria e um encerramento forçado pode deixar: nosso pelo nome."""
_CACHE_FILE = re.compile(r"^[0-9a-f]{32}\.(?:part|mp4|m4a|gain)$")
"""Nome de arquivo do cache: `.mp4` de janela ou proxy, `.m4a` do áudio contínuo, `.gain` do ganho de normalização e `.part`
de qualquer derivado em preparo."""
_ENTRY_REQUIRED = frozenset({"device", "inode", "sha256"})
_ENTRY_OPTIONAL = frozenset({"protected", "kind", "key", "codec", "first", "end", "source", "priming"})
_CONTENT_KEY = re.compile(r"^[0-9a-f]{64}$")
_WINDOW_CODEC = re.compile(r"^avc1\.[0-9a-f]{6}$")
_AUDIO_CODEC = re.compile(r"^mp4a\.40\.[0-9]{1,2}$")
AUDIO_PRIMING_MAX = 8192
"""Teto de sanidade do `priming` do manifesto (o do encoder AAC é 1.024 amostras)."""
_MANIFEST_LOCK = threading.RLock()
"""Parte da trava do manifesto que vale entre threads do processo (vigia e jobs do servidor); a que vale entre processos é
o mutex nomeado de `_manifest_lock`, que sempre a toma primeiro."""
_MANIFEST_HELD = threading.local()
"""Nomes de mutex que a thread corrente já segura, com a profundidade, para o reingresso não esperar de novo."""
_WAIT_OBJECT_0 = 0
_WAIT_ABANDONED = 0x80
"""Resultados de `WaitForSingleObject` que entregam a posse; `_WAIT_ABANDONED` é o dono anterior que morreu segurando a trava:
o manifesto só muda por `os.replace` atômico, então o estado em disco é consistente e a posse vale."""


@contextmanager
def _manifest_lock(root: Path):
    """Trava de toda leitura, alteração e gravação do manifesto do cache do trabalho `root`, entre threads e entre processos.

    O manifesto é gravado pelo servidor da interface e, desde a 2.7.0, por `render full` e `render preview` (ganho de
    normalização), processos separados: só a `threading.RLock` perdia entradas e, no Windows, o `os.replace` falhava com
    `PermissionError`. Soma à trava de thread um mutex nomeado por trabalho (`instance.presence_name` + `MANIFEST_LOCK_SUFFIX`,
    o padrão da posse da UI-02, com o mesmo `_kernel32`), tomado pela thread no primeiro nível e mantido nos reingressos.
    Vencido `MANIFEST_LOCK_WAIT_S`, ou sem como nomear o trabalho, levanta o erro seguro de reprodução sem entrar: o
    chamador não grava nada (a CLI segue sem registrar o derivado, a interface devolve o erro).
    Fora do Windows, o mutex é `flock` exclusivo no arquivo de mesmo nome da pasta privada de travas
    (`instance.open_posix_lock_file`), conferido a cada `MANIFEST_POSIX_POLL_S` até o mesmo prazo; o kernel o solta se o dono
    morrer segurando, e o estado em disco segue consistente pelo mesmo motivo do `_WAIT_ABANDONED`.
    """
    with _MANIFEST_LOCK:
        from . import instance

        try:
            name = instance.presence_name(root) + MANIFEST_LOCK_SUFFIX
        except OSError as error:
            raise playback.playback_failed() from error
        held = _MANIFEST_HELD.__dict__.setdefault("names", {})
        if name in held:
            held[name] += 1
            try:
                yield
            finally:
                held[name] -= 1
            return
        if not is_windows():
            with _posix_manifest_lock(name):
                held[name] = 1
                try:
                    yield
                finally:
                    del held[name]
            return
        kernel32 = instance._kernel32()
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            raise playback.playback_failed()
        try:
            if kernel32.WaitForSingleObject(handle, int(MANIFEST_LOCK_WAIT_S * 1000)) not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
                raise playback.playback_failed()
            held[name] = 1
            try:
                yield
            finally:
                del held[name]
                kernel32.ReleaseMutex(handle)
        finally:
            kernel32.CloseHandle(handle)


MANIFEST_POSIX_POLL_S = 0.01
"""Intervalo entre tentativas de `flock` da trava do manifesto fora do Windows."""


@contextmanager
def _posix_manifest_lock(name: str):
    """`flock` exclusivo do arquivo da trava nomeada `name`, esperando até `MANIFEST_LOCK_WAIT_S`; senão, erro seguro."""
    import fcntl

    from . import instance

    try:
        descriptor = instance.open_posix_lock_file(name, create=True)
    except OSError as error:
        raise playback.playback_failed() from error
    try:
        deadline = time.monotonic() + MANIFEST_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise playback.playback_failed() from None
                time.sleep(MANIFEST_POSIX_POLL_S)
        yield
    finally:
        os.close(descriptor)


FOREGROUND_SLOT_WAIT_S = 10.0
"""Quanto o trecho do cursor (e o áudio) espera uma vaga quando as três estão com processos que ele não pode
recolher, o que só acontece enquanto um processo encerrado ainda não devolveu a sua; passado o prazo é erro."""
SLOT_RECHECK_S = 0.5
"""Intervalo máximo entre duas conferências de quem espera vaga (página que saiu, plano que mudou)."""
CLIENT_POLL_S = 0.05
"""Intervalo com que se confere se o navegador abandonou um pedido de janela em preparo."""
_ADOPTION_ATTEMPTS = 3
"""Quantas vezes um pedido que esperava o job de outro refaz a eleição quando esse job falha (cancelado,
recolhido ou abandonado), em vez de herdar a falha de um render que só ele ainda quer."""
GPU_COOLDOWN_S = 300.0
"""Quanto a GPU fica fora de uso depois de uma tentativa que falhou por conta própria (janela ou proxy), para o retorno
à CPU não custar, a cada janela e a cada proxy, uma tentativa que acabou de mostrar que não completa."""
AUTO_PROXY_PARALLEL_GPU = 2
AUTO_PROXY_PARALLEL_CPU = 1
"""Proxies automáticos simultâneos por sessão: dois com a GPU (NVDEC e NVENC deixam a CPU livre) e um na CPU, onde o
`libx264` já ocupa os núcleos. Dentro dos três FFmpeg da sessão, sempre como fundo."""
VIDEO_HEAD_LIMIT_BYTES = 64 * 1024 * 1024
"""Teto do que se lê até completar o primeiro fragmento da janela (inicialização e `moof`/`mdat`); é limite de
leitura do cabeçalho do transporte, não quota do cache."""
CEILING_DISCARD_ORDER = ("unused_windows", "unused_audio", "unused_proxies", "unused_gains")
"""Grupos que o teto por trabalho descarta, nesta ordem (decisão 5 da spec), cada um dos menos usados recentemente para
os mais: janelas que nenhuma versão exibida usa, o áudio contínuo que nenhuma versão exibida usa (passo 8b: refazê-lo custa
dezenas de segundos, mais que uma janela e muito menos que um proxy), proxies cuja fonte nenhuma versão exibida usa e, por
último, o ganho de normalização que nenhuma versão exibida usa (o arquivo tem cerca de 200 bytes, mas refazê-lo custa a
medição do episódio, de 4 a 10 minutos). O que a versão exibida usa nunca entra; `capabilities` lê esta tupla."""
PRESSURE_DISCARD_ORDER = ("unused_windows", "unused_audio", "displayed_windows", "unused_proxies", "displayed_audio",
                          "displayed_proxies", "unused_gains", "displayed_gains")
"""Grupos que a pressão de disco real (escrita sem espaço) descarta, nesta ordem: refazer uma janela custa segundos, o
áudio contínuo dezenas de segundos e um proxy minutos, então o mais caro vai por último. Decisão do líder: sob pressão as
janelas da versão exibida saem ANTES dos proxies sem uso (a escrita que falhou precisa de espaço e uma janela é a perda mais
barata), diferente do teto, que nunca toca na versão exibida; o áudio da versão exibida só sai depois dos proxies sem uso
(o arquivo é pequeno, ~10 MB num episódio, e destrava todas as buscas). O ganho de normalização é o último de todos: o
arquivo é minúsculo e refazê-lo custa a medição inteira, então só sai quando nada mais libera espaço. Em qualquer grupo nunca
sai o que um render ou um envio está lendo, nem a janela que `video()` acabou de devolver (`SERVED_WINDOW_GRACE_S`). `capabilities` lê esta tupla."""
SERVED_WINDOW_GRACE_S = 10.0
"""Quanto a janela que `video()` acaba de devolver a um pedido do servidor fica protegida do descarte enquanto o servidor
ainda não a abriu para leitura (`open_video`): ele chama um logo depois do outro, sem a trava no meio, e sem isso a pressão
de disco podia descartar a janela nesse intervalo. `open_video` encerra a marca (a partir dali quem protege é
`_active_paths`); sem ele a marca vale por este prazo. Só `video(..., hold=True)` marca, e só o servidor o pede: o
chamador direto (pré-carga, testes) não abre a janela depois, e a marca o impediria de descartar o que quer descartar.

ponytail: o prazo é uma rede de segurança para o `hold` que nunca vira `open_video` (o servidor falha antes de abrir a
janela) e a janela fica protegida por até 10 s sem leitor; trocar por uma posse liberada explicitamente (um contexto que
cobre `video()` e `open_video()`) se esse intervalo pesar sob pressão de disco. Sob pressão, se a janela servida há menos
de 10 s é o único candidato, a escrita que falhou por falta de espaço pode parar com o erro seguro em vez de descartá-la
(o descarte a pula, como `_reading`), e o pedido seguinte refaz o que faltou depois que o prazo ou o `open_video` a soltar."""


def window_of_frame(rate: Fraction, frame: int) -> int:
    """Índice (base 0) da janela nominal que contém `frame`, pela grade racional do produto."""
    return math.ceil(Fraction(frame + 1, 1) / rate / REVIEW_WINDOW_SECONDS) - 1


def window_frames(rate: Fraction, total: int, window: int) -> tuple[int, int]:
    """Primeiro quadro e fim exclusivo da janela `window`, sem arredondar a taxa (em 30000/1001 a janela 0 acaba no 149)."""
    first = math.floor(window * REVIEW_WINDOW_SECONDS * rate)
    end = min(total, math.floor((window + 1) * REVIEW_WINDOW_SECONDS * rate))
    return first, end


def preload_order(cursor: int, total: int, *, following: int = PRELOAD_AHEAD_WINDOWS,
                  previous: int = PRELOAD_BEHIND_WINDOWS) -> list[int]:
    """Ordem em que a pré-carga atende as `total` janelas do episódio em volta da janela `cursor` (A3).

    A do cursor primeiro; depois as `following` seguintes; depois as `previous` anteriores mais próximas (do cursor para
    trás); e o resto, primeiro o que vem depois do cursor, em ordem de tempo, e por fim o que vem antes, da mais próxima
    à mais distante. Cada janela aparece uma vez, então mover a agulha só reordena, nunca duplica nem esquece trabalho.
    """
    if total <= 0:
        return []
    cursor = min(max(cursor, 0), total - 1)
    after = list(range(cursor + 1, total))
    before = list(range(cursor - 1, -1, -1))
    return [cursor, *after[:following], *before[:previous], *after[following:], *before[previous:]]


def _codec_prefix(info: dict, length: int) -> bytes:
    """Extrai os primeiros bytes do extradata que o FFprobe apresenta em hexadecimal."""
    data = info.get("extradata")
    if not isinstance(data, str):
        raise ValueError("extradata ausente")
    match = re.match(r"\s*00000000:\s+([0-9a-fA-F]{4})(?:\s+([0-9a-fA-F]{4}))?", data)
    if match is None:
        raise ValueError("extradata inválido")
    result = bytes.fromhex(match.group(1) + (match.group(2) or ""))
    if len(result) < length:
        raise ValueError("extradata incompleto")
    return result[:length]


def audio_codec(initialization: bytes) -> str:
    """Extrai o object type AAC do init MP4 efetivamente enviado pelo encoder."""
    executable = resolve_executable("ffprobe")
    if executable is None:
        raise playback.playback_failed()
    try:
        result = subprocess.run([str(executable), "-v", "error", "-select_streams", "a:0", "-show_entries",
            "stream=codec_name,codec_tag_string,extradata", "-show_data", "-of", "json", "pipe:0"],
            input=initialization, capture_output=True, check=False, timeout=15, shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW if is_windows() else 0)
        streams = json.loads(result.stdout)["streams"]
        if result.returncode != 0 or len(streams) != 1:
            raise ValueError
        info = streams[0]
        if info["codec_name"] != "aac" or info["codec_tag_string"] != "mp4a":
            raise ValueError
        first, second = _codec_prefix(info, 2)
        object_type = first >> 3
        if object_type == 31:
            object_type = 32 + ((first & 7) << 3) + (second >> 5)
        if not 1 <= object_type <= 95:
            raise ValueError
        return f"mp4a.40.{object_type}"
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, IndexError) as error:
        raise playback.playback_failed() from error


def read_audio_initialization(stream) -> tuple[bytes, bytes]:
    """Lê ftyp e moov completos, preservando os bytes recebidos além da inicialização.

    O teto de 1 MiB limita só o cabeçalho do transporte; não é quota do cache de revisão.
    """
    data = bytearray()
    offset = 0
    seen_ftyp = False
    limit = 1024 * 1024
    while True:
        if len(data) - offset >= 8:
            size = int.from_bytes(data[offset:offset + 4], "big")
            kind = bytes(data[offset + 4:offset + 8])
            header = 8
            if size == 1:
                if len(data) - offset < 16:
                    size = None
                else:
                    size = int.from_bytes(data[offset + 8:offset + 16], "big")
                    header = 16
            if size is not None:
                if size < header or size > limit or offset + size > limit:
                    raise playback.playback_failed()
                if len(data) >= offset + size:
                    if offset == 0 and kind != b"ftyp":
                        raise playback.playback_failed()
                    if kind == b"ftyp":
                        seen_ftyp = True
                    offset += size
                    if kind == b"moov":
                        if not seen_ftyp:
                            raise playback.playback_failed()
                        return bytes(data[:offset]), bytes(data)
                    continue
        if len(data) >= limit:
            raise playback.playback_failed()
        chunk = stream.read1(min(65536, limit - len(data)))
        if not chunk:
            raise playback.playback_failed()
        data.extend(chunk)


AUDIO_FRAME_SAMPLES = 1024
"""Amostras de cada pacote AAC: o encoder nativo do FFmpeg emite sempre 1.024, e o fMP4 da revisão tem um fragmento por pacote."""


@dataclass(frozen=True)
class AudioIndex:
    """Mapa de um áudio contínuo publicado: onde acaba a inicialização, onde começa cada fragmento e onde termina o último.

    O arquivo é o que o FFmpeg escreve com `review_audio_output_arguments`: `ftyp` e `moov`, depois `moof` e `mdat` por pacote
    AAC (o primeiro é o pacote de priming) e um `mfra` final que não se entrega. `ticks` guarda o `tfdt` de cada fragmento (em
    amostras de 48 kHz) e `offsets` o byte do `moof` dele. Os `ticks` são lidos do arquivo, não calculados: o encoder segue os
    timestamps do filtro. O grafo de áudio atual os refaz pela contagem de amostras no fim da cadeia de ganho de normalização e
    limiter (`ffmpeg_graph.SAMPLE_COUNT_TIMESTAMPS`), então um arquivo novo tem `tfdt` igual a `k * 1024`. A leitura segue tolerante a
    um passo maior: antes dessa correção o `loudnorm` deixava um salto perto do fim (460 amostras, 9,6 ms, no S04E41 real), e
    um salto de timestamp do encoder vale como está gravado. Com isso o servidor escolhe o fragmento que cobre qualquer
    instante sem abrir FFmpeg: `start_for`.
    """

    init_end: int
    offsets: tuple[int, ...]
    ticks: tuple[int, ...]
    end: int

    def start_for(self, position: Fraction, priming: int, preroll: int = REVIEW_AUDIO_PREROLL_PACKETS) -> int | None:
        """Byte do primeiro fragmento a enviar para um cursor em `position` segundos, ou `None` além do último pacote.

        O pacote de `tfdt` T carrega as amostras de áudio `[T - priming, T + 1024 - priming)` (o `timestampOffset` do navegador,
        `origem - priming`, põe o pacote 0, o de priming, antes do instante 0). O que cobre a amostra do cursor é o último pacote
        com `T <= amostra + priming`, e `preroll` pacotes antes dele alimentam o decoder frio (ver
        `limits.REVIEW_AUDIO_PREROLL_PACKETS`). Um cursor num salto de timestamp cai no pacote anterior ao salto (a amostra sem
        pacote é silêncio, como no fluxo antigo). O cursor depois do fim do último pacote não tem áudio: o servidor responde 204.
        """
        wanted = math.floor(position * live.LIVE_AUDIO_SAMPLE_RATE) + priming
        if wanted >= self.ticks[-1] + AUDIO_FRAME_SAMPLES:
            return None
        covering = max(0, bisect.bisect_right(self.ticks, wanted) - 1)
        return self.offsets[max(0, covering - preroll)]


def _mp4_box(data, offset: int, limit: int) -> tuple[bytes, int, int]:
    """Cabeçalho da caixa em `offset`: `(tipo, tamanho do cabeçalho, tamanho total)`, sempre dentro de `limit`.

    Recusa caixa truncada e a de tamanho zero ("até o fim"), que o encoder do áudio nunca escreve.
    """
    if limit - offset < 8:
        raise ValueError("caixa truncada")
    size, kind = struct.unpack_from(">I4s", data, offset)
    header = 8
    if size == 1:
        if limit - offset < 16:
            raise ValueError("caixa truncada")
        size = struct.unpack_from(">Q", data, offset + 8)[0]
        header = 16
    if size < header or offset + size > limit:
        raise ValueError("tamanho de caixa inválido")
    return kind, header, size


def _moof_decode_time(data, start: int, end: int) -> int:
    """`baseMediaDecodeTime` do único `traf` de um `moof` (caixa `tfdt`, versão 0 de 32 bits ou 1 de 64 bits)."""
    offset, found = start, None
    while offset < end:
        kind, header, size = _mp4_box(data, offset, end)
        if kind == b"traf":
            if found is not None:
                raise ValueError("mais de uma trilha no fragmento")
            inner, found = offset + header, -1
            while inner < offset + size:
                child, child_header, child_size = _mp4_box(data, inner, offset + size)
                if child == b"tfdt":
                    body = inner + child_header
                    found = struct.unpack_from(">I" if data[body] == 0 else ">Q", data, body + 4)[0]
                inner += child_size
        offset += size
    if found is None or found < 0:
        raise ValueError("fragmento sem tfdt")
    return found


def scan_audio_fragments(path: Path) -> AudioIndex:
    """Mapeia o áudio contínuo publicado e prova a estrutura do que o encoder escreveu; fora disso é `PLAYBACK_FAILED`.

    Confere a ordem das caixas (`ftyp`, `moov`, pares `moof` e `mdat`, `mfra` só no fim), que cada `moof` é seguido do seu `mdat`,
    que o primeiro `tfdt` é zero (o `timestampOffset` do navegador conta com isso) e que os `tfdt` avançam sem sobrepor pacotes
    (passo de pelo menos 1.024 amostras); um passo maior é um salto de timestamp do próprio encoder e vale. Pacote que falta ou
    arquivo cortado não se distinguem de um salto só pelo arquivo: o código de saída do FFmpeg e o SHA-256 do manifesto é que os
    cobrem. É a validação do que a pré-carga publica e o mapa que o servidor usa; roda numa thread de trabalho (cerca de 0,1 s
    por 20 mil fragmentos). O erro público não leva caminho nem o que a validação viu.
    """
    try:
        with path.open("rb") as handle:
            total = os.fstat(handle.fileno()).st_size
            if total < 16:
                raise ValueError("arquivo curto")
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                kind, _, size = _mp4_box(data, 0, total)
                if kind != b"ftyp":
                    raise ValueError("sem ftyp")
                offset = size
                kind, _, size = _mp4_box(data, offset, total)
                if kind != b"moov":
                    raise ValueError("sem moov")
                offset += size
                init_end, offsets, ticks, trailer = offset, [], [], False
                while offset < total:
                    kind, header, size = _mp4_box(data, offset, total)
                    if trailer:
                        raise ValueError("caixa depois do mfra")
                    if kind == b"moof":
                        tick = _moof_decode_time(data, offset + header, offset + size)
                        # O primeiro pacote parte de zero e os seguintes nunca sobrepõem o anterior.
                        if (tick != 0) if not ticks else (tick < ticks[-1] + AUDIO_FRAME_SAMPLES):
                            raise ValueError("fragmento fora da sequência")
                        follower, _, follower_size = _mp4_box(data, offset + size, total)
                        if follower != b"mdat":
                            raise ValueError("moof sem mdat")
                        offsets.append(offset)
                        ticks.append(tick)
                        offset += size + follower_size
                        end = offset
                    elif kind == b"mfra" and offsets:
                        trailer = True
                        offset += size
                    else:
                        raise ValueError("caixa desconhecida")
                if not offsets:
                    raise ValueError("sem fragmentos")
                return AudioIndex(init_end, tuple(offsets), tuple(ticks), end)
    except (ValueError, struct.error, IndexError, OSError) as error:
        raise playback.playback_failed() from error


def detect_gpu() -> bool:
    """O FFmpeg expõe NVENC e decode CUDA e há um `nvidia-smi` local: a GPU da revisão é candidata.

    Não prova que a GPU funciona (`dependencies.gpu_acceleration_available` só lista encoders e hwaccels): a primeira
    tentativa real confirma, e a falha volta à CPU. Função própria porque é o ponto que a bench força para CPU, em
    processo, sem opção no produto, e que os testes substituem.
    """
    return bool(dependencies.gpu_acceleration_available()) and resolve_executable("nvidia-smi") is not None


def read_video_head(stream) -> tuple[bytes, bytes]:
    """Lê a inicialização (`ftyp` e `moov`) e o primeiro fragmento completo (`moof` e `mdat`) de uma janela.

    Devolve `(inicialização, bytes lidos)`; os bytes lidos incluem a inicialização e o que vier junto além do primeiro
    fragmento. Leva só o necessário para o navegador poder tocar algo: o FFmpeg da janela fecha um fragmento a cada
    quadro-chave (0,5 s). Fim do stream antes de um fragmento completo, caixa fora do formato ou acima do teto de
    leitura é `PLAYBACK_FAILED`, antes de qualquer envio.
    """
    initialization, raw = read_audio_initialization(stream)
    data = bytearray(raw)
    offset = len(initialization)
    seen_moof = False
    while True:
        if len(data) - offset >= 8:
            size = int.from_bytes(data[offset:offset + 4], "big")
            kind = bytes(data[offset + 4:offset + 8])
            header = 8
            if size == 1:
                if len(data) - offset < 16:
                    size = None
                else:
                    size = int.from_bytes(data[offset + 8:offset + 16], "big")
                    header = 16
            if size is not None:
                if size < header or size > VIDEO_HEAD_LIMIT_BYTES:
                    raise playback.playback_failed()
                if len(data) >= offset + size:
                    offset += size
                    if kind == b"moof":
                        seen_moof = True
                    elif kind == b"mdat":
                        if not seen_moof:
                            raise playback.playback_failed()
                        return initialization, bytes(data)
                    continue
        if len(data) >= VIDEO_HEAD_LIMIT_BYTES:
            raise playback.playback_failed()
        chunk = stream.read1(min(65536, VIDEO_HEAD_LIMIT_BYTES - len(data)))
        if not chunk:
            raise playback.playback_failed()
        data.extend(chunk)


def video_codec(initialization: bytes, render: live.LiveRender) -> str:
    """Codec MSE (`avc1.PPCCLL`) do `avcC` da inicialização que o encoder enviou, antes de o arquivo existir.

    É o que permite mandar os cabeçalhos HTTP junto com o primeiro fragmento. Confere também o codec (`h264` em `avc1`)
    e as dimensões da janela; `_validate_video` repete a conferência no arquivo inteiro e o servidor recusa codec diferente.
    """
    executable = resolve_executable("ffprobe")
    if executable is None:
        raise playback.playback_failed()
    try:
        result = subprocess.run([str(executable), "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=codec_name,codec_tag_string,extradata,width,height", "-show_data", "-of", "json", "pipe:0"],
            input=initialization, capture_output=True, check=False, timeout=15, shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW if is_windows() else 0)
        streams = json.loads(result.stdout)["streams"]
        if result.returncode != 0 or len(streams) != 1:
            raise ValueError
        info = streams[0]
        if (info["codec_name"] != "h264" or info["codec_tag_string"] != "avc1"
                or int(info["width"]) != render.width or int(info["height"]) != render.height):
            raise ValueError
        avcc = _codec_prefix(info, 4)
        if avcc[0] != 1:
            raise ValueError
        return "avc1." + avcc[1:].hex()
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, IndexError) as error:
        raise playback.playback_failed() from error


def _exception_kind(error: BaseException) -> str:
    """Tipo da exceção (e o da causa, quando há) para o log: só nomes de classe, nunca a mensagem nem o traceback.

    A falha de validação e a do FFmpeg chegam como `CliError` (`playback_failed`); o tipo da causa é o que distingue,
    por exemplo, um `ValueError` de validação de um `ProcessExecutionError`.
    """

    cause = error.__cause__
    if cause is None:
        return type(error).__name__
    return f"{type(error).__name__} causada por {type(cause).__name__}"


def _job_kind(key: tuple[str, str, str, str, int]) -> str:
    """Identifica um job por sessão, versão, resolução e início, sem revelar esses dados."""
    return "review-video-" + hashlib.sha256(repr(key).encode("utf-8")).hexdigest()


def _valid_cached_file(path: Path, digest: str) -> bool:
    """Só lê arquivo próprio regular e compara todo o conteúdo, não apenas tamanho ou mtime."""
    if has_reparse_ancestor(path.parent) or not is_regular_path(path) or path.stat().st_nlink != 1:
        return False
    return sha256_file(path) == digest


def _owned_cache_file(path: Path, digest: str) -> bool:
    """Derivado do cache que ainda se serve: próprio (consta do manifesto com a identidade que o arquivo tem agora),
    regular, sem alias físico e com o checksum registrado.

    Entrada em quarentena (fora do manifesto ou com identidade divergente) nunca é servida, mesmo com bytes iguais
    aos registrados: já não se sabe que o arquivo é o que o job criou. Só vale para arquivo do cache; o proxy
    explícito da CLI tem a própria validação (`_valid_cached_file`).
    """
    try:
        if has_reparse_ancestor(path.parent) or not is_regular_path(path):
            return False
        info = path.stat()
        if info.st_nlink != 1:
            return False
        entry = _owned_manifest(path.parent).get(path.name)
        if (entry is None or entry["sha256"] != digest
                or (info.st_dev, info.st_ino) != (entry["device"], entry["inode"])):
            return False
        return sha256_file(path) == digest
    except (CliError, OSError):
        return False


def _cache_bytes(directory: Path) -> int:
    """Quanto a árvore própria ocupa agora, para o teto por trabalho: todo arquivo regular direto dela.

    Inclui o que o cache publicou, o `.part` em preparo, o marcador e o manifesto e também os arquivos em quarentena,
    que ocupam o disco do trabalho mesmo sem poderem ser apagados. Não segue link nem reparse point: só `lstat`.
    """
    total = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue  # sumiu entre a listagem e a leitura (um job terminando): não ocupa mais nada
    return total


def _plans_scan(root: Path) -> WorkdirPlans | None:
    """Leitura única dos planos do trabalho (a raiz e `plans/<nome>/`), ou `None` quando `plans/` é inseguro.

    É a fonte única das fontes que a interface protege: o `ui clean` e a vigia do servidor leem os planos por aqui
    (`read_workdir_plans`), sem laço próprio. Quem recebe `None` trata como "não se sabe o que os planos usam".
    """
    try:
        return read_workdir_plans(root)
    except CliError:
        return None


def _protected_sources(scan: WorkdirPlans | None) -> tuple[Path, ...]:
    """União das fontes que resolvem em TODOS os planos, legíveis ou não, para proteger antes do descarte.

    Plano ilegível por uma fonte quebrada continua usando as outras: as fontes parciais dele (`partial_sources`) entram
    aqui, então um arquivo do cache que ele usa não é apagado nem aposentado. Nenhuma fonte sem a leitura dos planos.
    """
    if scan is None:
        return ()
    declared = (*scan.sources.values(), *scan.partial_sources.values())
    return tuple(source.path for sources in declared for source in sources)


def _known_sources(scan: WorkdirPlans | None) -> tuple[Path, ...] | None:
    """Fontes de todos os planos, ou `None` quando não se sabe o que algum plano usa.

    `None` é leitura impossível (`plans/` inseguro), `plan.json` da raiz ausente ou qualquer plano ilegível: quem decide
    soltar uma proteção só o faz com a lista completa e conhecida.
    """
    if scan is None or scan.unreadable or "plan.json" not in scan.sources:
        return None
    return _protected_sources(scan)


def _plan_sources_known(root: Path) -> tuple[Path, ...] | None:
    """Fontes reconhecíveis de todos os planos em disco, ou `None` quando não se sabe o que os planos usam."""
    return _known_sources(_plans_scan(root))


def _root_plan_sources(root: Path) -> tuple[Path, ...]:
    """Fontes que resolvem no `plan.json` da raiz, sem olhar `plans/` (nenhuma se ele não é legível).

    Fallback de `_plan_sources` quando a leitura de `plans/` recusa: a 2.2.1 sempre protegia as fontes do plano da raiz
    e `plans/` inseguro não pode enfraquecer essa camada contra perda de dados. Usa a mesma extração de fontes da leitura
    única (`_declared_sources`), restrita à raiz; quem decide soltar proteção continua usando `_known_sources` (`None`).
    """
    try:
        _, document = _read_plan(root)
    except CliError:
        return ()
    return tuple(source.path for source in _declared_sources(root, document)[0])


def _plan_sources(root: Path) -> tuple[Path, ...]:
    """Fontes dos planos para protegê-las antes do descarte: a união de todos os planos, ou só as da raiz com `plans/` inseguro."""
    scan = _plans_scan(root)
    return _root_plan_sources(root) if scan is None else _protected_sources(scan)


def _cession_ended(path: Path, root: Path) -> bool:
    """A cessão de `path` como fonte do plano terminou: o plano em disco é legível e não usa mais o arquivo.

    Plano ilegível, `sources` fora do formato, ou qualquer dúvida ao conferir (`_guard_source` também recusa quando não
    consegue ler o arquivo) mantêm a proteção: sem saber o que o plano usa nada que já foi cedido é apagado.
    """
    known = _plan_sources_known(root)
    if known is None:
        return False
    try:
        _guard_source(path, known)
    except CliError:
        return False
    return True


def _guard_source(path: Path, sources: tuple[Path, ...]) -> None:
    """Recusa excluir qualquer caminho ou identidade física que seja fonte conhecida."""
    try:
        identity = path.stat()
        name = os.path.normcase(os.path.abspath(path))
        for source in sources:
            if os.path.normcase(os.path.abspath(source)) == name:
                raise playback.playback_failed()
            try:
                info = source.stat()
            except OSError:
                continue
            if (identity.st_dev, identity.st_ino) == (info.st_dev, info.st_ino):
                raise playback.playback_failed()
    except OSError as error:
        raise playback.playback_failed() from error


def _has_legacy_marker(directory: Path) -> bool:
    """A árvore tem exatamente o marcador de um formato anterior (a phase 8), sem link em nenhum componente."""
    marker = directory / ".owner"
    return (not has_reparse_ancestor(directory) and is_regular_path(marker)
            and marker.stat().st_size in {len(item) for item in _LEGACY_MARKERS}
            and marker.read_bytes() in _LEGACY_MARKERS)


def _cache_directory(root: Path) -> Path:
    """Cria ou reconhece somente a árvore própria, sem adotar conteúdo alheio.

    Cache de formato anterior nunca é adotado: se o marcador é o de um formato conhecido, a árvore inteira é
    descartada por `cleanup_review`, que só apaga o que prova ser próprio (marcador, manifesto, identidade,
    sem alias físico nem fonte do plano) e levanta o erro seguro de reprodução se algo não for provado; nesse
    caso nada é apagado nem adotado e o pedido falha com esse erro.
    """
    parent = root / ".tmp"
    _ensure_directory(parent)
    directory = parent / CACHE_DIRECTORY
    if os.path.lexists(directory):
        with _manifest_lock(root):
            if _has_legacy_marker(directory):
                cleanup_review(root)
    if not os.path.lexists(directory):
        directory.mkdir()
        (directory / ".owner").write_bytes(_MARKER)
    if (has_reparse_ancestor(directory) or not is_regular_path(directory / ".owner")
        or (directory / ".owner").stat().st_size != len(_MARKER)
        or (directory / ".owner").read_bytes() != _MARKER):
        raise playback.playback_failed()
    return directory


def _valid_entry(name: str, entry: object) -> bool:
    """Forma exata de uma entrada do manifesto: identidade e checksum, mais, se publicada, a chave do índice.

    Sem `kind` é entrada de propriedade pura (o `.part` em preparo, ou entrada do formato antigo). Com `kind`,
    janela, proxy automático ou áudio contínuo, traz tudo o que o servidor novo precisa para indexá-lo sem reabrir o arquivo.
    """
    if not isinstance(entry, dict) or _CACHE_FILE.fullmatch(name) is None:
        return False
    keys = set(entry)
    if not _ENTRY_REQUIRED <= keys <= _ENTRY_REQUIRED | _ENTRY_OPTIONAL:
        return False
    if type(entry["device"]) is not int or type(entry["inode"]) is not int:
        return False
    if "protected" in entry and entry["protected"] is not True:
        return False
    digest = entry["sha256"]
    if digest is not None and (not isinstance(digest, str) or _CONTENT_KEY.fullmatch(digest) is None):
        return False
    extra = keys - _ENTRY_REQUIRED - {"protected"}
    if "kind" not in entry:
        return not extra
    if digest is None or not isinstance(entry.get("key"), str) or _CONTENT_KEY.fullmatch(entry["key"]) is None:
        return False
    if entry["kind"] == "gain":
        # O ganho de normalização é o único `.gain`; o nome vem da chave (`_gain_name`) e o conteúdo é pequeno.
        return name == _gain_name(entry["key"]) and extra == {"kind", "key"}
    if entry["kind"] == "audio":
        # O áudio contínuo é o único `.m4a`; janela e proxy são `.mp4`.
        return (name.endswith(".m4a") and extra == {"kind", "key", "codec", "priming"} and isinstance(entry["codec"], str)
                and _AUDIO_CODEC.fullmatch(entry["codec"]) is not None and type(entry["priming"]) is int
                and 0 < entry["priming"] <= AUDIO_PRIMING_MAX)
    if not name.endswith(".mp4"):
        return False
    if entry["kind"] == "window":
        return (extra == {"kind", "key", "codec", "first", "end"} and isinstance(entry["codec"], str)
                and _WINDOW_CODEC.fullmatch(entry["codec"]) is not None
                and type(entry["first"]) is int and type(entry["end"]) is int
                and 0 <= entry["first"] < entry["end"])
    if entry["kind"] == "proxy":
        source = entry.get("source")
        return (extra == {"kind", "key", "source"} and isinstance(source, dict)
                and set(source) == {"path", "size", "mtime_ns"} and isinstance(source["path"], str)
                and 0 < len(source["path"]) <= 4096 and type(source["size"]) is int and type(source["mtime_ns"]) is int
                and entry["key"] == _proxy_entry_key((source["path"], source["size"], source["mtime_ns"])))
    return False


GAIN_PROGRESS_MIX = 0.6
"""Fração do andamento da medição de sonoridade (S4) que cabe à passada que grava o mix (a que lê as fontes)."""

GAIN_PROGRESS_ESTIMATE = 0.7
"""Andamento quando a estimativa no PCM fica pronta e o áudio da revisão passa a tocar com ela (UI-04, 2.24.0)."""


RMDIR_SETTLE_ATTEMPTS = 10
"""Tentativas do `os.rmdir` final da limpeza do cache, a `RMDIR_SETTLE_S` uma da outra (meio segundo no total)."""

RMDIR_SETTLE_S = 0.05


def _rmdir_settling(target: Path) -> None:
    """`os.rmdir` que espera a pasta assentar: no Windows um arquivo apagado continua listado enquanto outro processo
    (antivírus, indexador) ainda o segura, e o `rmdir` logo depois do `unlink` falhava com "A pasta não está vazia"
    (WinError 145) sem nada de fato na pasta (registros de 2026-11-15 e 2026-11-29). Só essa falha é repetida, por meio
    segundo; arquivo alheio que continua lá esgota as tentativas e a falha propaga como antes.
    """

    for attempt in range(RMDIR_SETTLE_ATTEMPTS):
        try:
            os.rmdir(target)
            return
        except OSError as error:
            not_empty = error.errno == errno.ENOTEMPTY or getattr(error, "winerror", None) == 145
            if not not_empty or attempt == RMDIR_SETTLE_ATTEMPTS - 1:
                raise
            time.sleep(RMDIR_SETTLE_S)


def _proxy_entry_key(source_key: tuple[str, int, int]) -> str:
    """Chave de manifesto do proxy automático: o SHA-256 da validade da fonte (caminho, tamanho, `mtime_ns`)."""
    return hashlib.sha256(json.dumps(list(source_key), ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _owned_manifest(directory: Path) -> dict[str, dict]:
    """Lê o inventário próprio, recusando formatos e caminhos não reconhecidos.

    A leitura também é feita sob `_manifest_lock`: um leitor sem a trava segurava o arquivo no instante do `os.replace` de
    outro processo e o Windows recusava a troca. Quem lê para decidir e gravar (ler, alterar, gravar) mantém a trava em volta
    de tudo; o reingresso é gratuito.
    """
    manifest = directory / _MANIFEST
    with _manifest_lock(directory.parent.parent):
        if not os.path.lexists(manifest):
            return {}
        if not is_regular_path(manifest) or manifest.stat().st_nlink != 1:
            raise playback.playback_failed()
        return _read_manifest(manifest)


def _read_manifest(manifest: Path) -> dict[str, dict]:
    """Interpreta o arquivo do inventário (chamar com a trava do manifesto)."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        for name, entry in data.items():
            if not _valid_entry(name, entry):
                raise ValueError
        return data
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        raise playback.playback_failed() from error


def _replace_manifest(temporary: Path, manifest: Path) -> None:
    """`os.replace` do manifesto com poucas novas tentativas quando o Windows o recusa por um leitor momentâneo.

    O manifesto antigo segue intacto até a troca vencer, então esperar e repetir nunca perde entrada; esgotadas as tentativas o
    `PermissionError` propaga e a gravação inteira falha, sem manifesto parcial.
    """
    for attempt in range(MANIFEST_REPLACE_ATTEMPTS):
        try:
            os.replace(temporary, manifest)
            return
        except PermissionError:
            if attempt == MANIFEST_REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(MANIFEST_REPLACE_DELAY_S)


def _write_owned_manifest(directory: Path, data: dict[str, dict]) -> None:
    """Publica atomicamente o inventário, inclusive as cessões de fontes validadas (sob `_manifest_lock`, reentrante)."""
    with _manifest_lock(directory.parent.parent):
        _write_owned_manifest_locked(directory, data)


def _write_owned_manifest_locked(directory: Path, data: dict[str, dict]) -> None:
    """Corpo de `_write_owned_manifest`: temporário no cache e troca atômica, com a trava já tomada."""
    fd, raw = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=directory)
    identity = os.fstat(fd)
    temporary = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(data, output, sort_keys=True, separators=(",", ":"))
        _replace_manifest(temporary, directory / _MANIFEST)
    finally:
        if temporary.exists():
            info = temporary.stat()
            if (not is_regular_path(temporary) or info.st_nlink != 1 or
                (info.st_dev, info.st_ino) != (identity.st_dev, identity.st_ino)):
                raise playback.playback_failed()
            _guard_source(temporary, _plan_sources(directory.parent.parent))
            temporary.unlink()


def _record_owned(path: Path, digest: str | None, meta: dict | None = None, *, drop: tuple[str, ...] = ()) -> None:
    """Registra identidade (e, se publicado, a chave do índice) sem substituir uma eventual cessão de ownership.

    Numa única escrita atômica: grava a entrada de `path`, tira as de `drop` (o `.part` que acabou de virar o
    arquivo publicado) e as de qualquer outro `.part` cujo arquivo já não existe (o que um job que falhou
    deixa), para o manifesto de um cache que dura dias não crescer um registro por janela já descartada.
    Entrada cedida como fonte do plano nunca é tirada.
    """
    directory = path.parent
    with _manifest_lock(directory.parent.parent):
        if has_reparse_ancestor(directory) or not is_regular_path(path) or path.stat().st_nlink != 1:
            raise playback.playback_failed()
        info = path.stat()
        data = _owned_manifest(directory)
        previous = data.get(path.name)
        if previous and previous.get("protected"):
            raise playback.playback_failed()
        data[path.name] = {"device": info.st_dev, "inode": info.st_ino, "sha256": digest, **(meta or {})}
        gone = [name for name, entry in data.items()
                if name != path.name and not entry.get("protected")
                and (name in drop or (name.endswith(".part") and not os.path.lexists(directory / name)))]
        for name in gone:
            del data[name]
        _write_owned_manifest(directory, data)


def _gain_name(key: str) -> str:
    """Nome do arquivo do ganho no cache: os 32 primeiros caracteres da chave do áudio, que o manifesto guarda inteira."""
    return key[:32] + ".gain"


def gain_cache_load(root: Path, key: str) -> bytes | None:
    """Conteúdo do `.gain` da chave se o arquivo se prova próprio (manifesto, identidade, checksum), senão `None`.

    Não cria nada: sem a árvore do cache o ganho não existe. A prova é a das janelas (`_owned_cache_file`: regular, sem
    alias físico nem link, identidade e SHA-256 do manifesto), e o conteúdo só é interpretado por quem o lê
    (`loudness.decode_gain`, que recusa o que não é um registro válido). Erro de leitura do cache propaga (`CliError`,
    `OSError`) para o chamador tratar como cache vazio.
    """
    if not os.path.lexists(root / ".tmp" / CACHE_DIRECTORY):
        return None
    with _manifest_lock(root):
        directory = _cache_directory(root)
        path = directory / _gain_name(key)
        if not os.path.lexists(path):
            return None
        entry = _owned_manifest(directory).get(path.name)
        if (entry is None or entry.get("kind") != "gain" or entry.get("key") != key or entry.get("protected")
                or not _owned_cache_file(path, entry["sha256"])):
            return None
        data = path.read_bytes()
    return data if len(data) <= loudness.GAIN_FILE_MAX_BYTES and hashlib.sha256(data).hexdigest() == entry["sha256"] else None


def gain_cache_store(root: Path, key: str, payload: bytes, *, retry: Callable | None = None,
                     guard: Callable[[Path], None] | None = None) -> Path:
    """Grava o `.gain` da chave no cache com a mesma publicação própria dos demais derivados e devolve o caminho.

    `.part` com a propriedade registrada, renomeação atômica e registro do destino com o tipo e a chave (`_record_owned`),
    sob a trava do manifesto. Um `.gain` que já existe (valor recusado por `decode_gain`, ou de uma medição anterior) é
    substituído quando se prova próprio e passa pela barreira de fontes: com entrada no manifesto, pela identidade e sem
    cessão de fonte; órfão (sem entrada, o que uma gravação perdida deixa), pela árvore própria, por ser regular, de um só
    link e do tamanho de um `.gain`. Entrada com identidade trocada ou cessão, outro link físico ou fonte do plano falha
    (`PLAYBACK_FAILED`) e o valor segue valendo em memória. `retry` envolve as escritas que podem faltar espaço (o
    gerenciador passa `_storage_retry`, que descarta derivados e, sem nada, levanta o erro seguro; sem ele o `OSError`
    propaga); `guard` é a barreira de exclusão (padrão: fontes de todos os planos do trabalho).
    """
    run = retry or (lambda operation: operation())
    protect = guard or (lambda path: _guard_source(path, _plan_sources(root)))
    with _manifest_lock(root):
        directory = _cache_directory(root)
        destination = directory / _gain_name(key)
        if os.path.lexists(destination):
            if has_reparse_ancestor(directory) or not is_regular_path(destination):
                raise playback.playback_failed()
            info = destination.stat()
            entry = _owned_manifest(directory).get(destination.name)
            # Órfão (arquivo `.gain` sem entrada no manifesto, o que uma gravação perdida ou interrompida deixa) é refeito:
            # o nome vem da chave e o conteúdo é derivável, então manter a recusa fazia toda full medir de novo e a revisão
            # ficar muda até `ui clean`. A prova de propriedade é a da árvore (marcador `.owner` em `_cache_directory`, sem
            # link nem reparse point), o arquivo regular de um só link, de tamanho de `.gain`, e a barreira de fontes
            # (`protect`, abaixo). Entrada existente com identidade trocada ou cessão de fonte continua recusando.
            if entry is None:
                if info.st_nlink != 1 or info.st_size > loudness.GAIN_FILE_MAX_BYTES:
                    raise playback.playback_failed()
            elif (entry.get("protected") or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != (entry["device"], entry["inode"])):
                raise playback.playback_failed()
            protect(destination)
            destination.unlink()
        temporary = directory / (secrets.token_hex(16) + ".part")
        digest = hashlib.sha256(payload).hexdigest()
        identity = None
        try:
            with run(lambda: temporary.open("xb", buffering=0)) as output:
                identity = os.fstat(output.fileno())
                run(lambda: _record_owned(temporary, None))
                run(lambda: output.write(payload))
            run(lambda: os.rename(temporary, destination))
            run(lambda: _record_owned(destination, digest, {"kind": "gain", "key": key}, drop=(temporary.name,)))
        except BaseException:
            # Falha em qualquer ponto (inclusive disco cheio): nada parcial fica; só se apaga o que este chamador criou.
            for created in (destination, temporary):
                try:
                    info = created.stat()
                    if (identity is not None and (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino)
                            and info.st_nlink == 1):
                        protect(created)
                        created.unlink()
                except (CliError, OSError):
                    pass
            raise
    return destination


def protect_validated_sources(root: Path, records: list[dict]) -> None:
    """Registra cessão durável antes de publicar um snapshot que usa arquivo do cache como fonte.

    Não adquire o lock do manager: a vigia pode chamá-la enquanto jobs consultam o estado.
    O manifesto é compartilhado com a adoção e a limpeza de outro processo, que não veem a memória do servidor.

    Nunca levanta por inconsistência do cache, porque a vigia do plano a chama antes de publicar a versão e
    tomaria a falha por plano inválido (a tela ficava na versão anterior e a mensagem não citava o cache):
    - entrada cujo arquivo deixou de ser regular ou cuja identidade divergiu da registrada vai para quarentena: sai
      do manifesto e o arquivo fica no disco, sem ser servido nem apagado (sem entrada nenhuma exclusão o alcança,
      e a cessão de fonte, se havia, deixa de ser necessária pelo mesmo motivo);
    - cache atrás de link ou reparse point, ou manifesto ilegível, não é confiável e nenhuma exclusão o alcança
      (`_retire_path`, `_unlink_created` e `cleanup_review` recusam por conta própria), então não há o que
      registrar e a versão é publicada.
    Falha de escrita do manifesto (disco cheio, permissão) continua propagando: sem a cessão durável a versão não
    é publicada, e o `except Exception` da vigia a mostra como falha interna.

    A cessão termina quando o plano deixa de usar o arquivo (phase 9, passo 6): a marca `protected` de uma entrada
    que a versão validada não usa mais é solta, desde que o plano em disco seja legível e também não a use
    (`_cession_ended`); com o plano ilegível, ou que já voltou a usá-la, a proteção fica. Sem isso a marca nunca
    expirava e bloqueava o descarte e a limpeza do cache para sempre.
    ponytail: a entrada solta volta a poder ser descartada, mas só entra de novo no índice do gerenciador na próxima
    adoção (`_adopt_persisted`), então até lá o arquivo ocupa o teto sem que o teto possa descartá-lo; reindexar na
    hora se uma cessão encerrada pesar no cache.
    """
    # ponytail: percorre todas as entradas do manifesto a cada chamada (cada exclusão e cada validação do plano),
    # barato com algumas centenas de janelas e linear no tamanho do cache; o teto por trabalho (30 GiB) o limita a
    # alguns milhares de entradas, e indexar só as entradas com chance de ser fonte se o teto permitir dezenas de milhares.
    directory = root / ".tmp" / CACHE_DIRECTORY
    if not os.path.lexists(directory):
        return
    with _manifest_lock(root):
        if has_reparse_ancestor(directory):
            return
        try:
            owned = _owned_manifest(directory)
        except CliError:
            return
        sources = tuple(Path(str(record["path"])) for record in records)
        changed = False
        for name, entry in list(owned.items()):
            path = directory / name
            if not os.path.lexists(path):
                continue
            try:
                info = path.stat() if is_regular_path(path) else None
            except OSError:
                continue
            if info is None or (info.st_dev, info.st_ino) != (entry["device"], entry["inode"]):
                del owned[name]
                changed = True
                continue
            try:
                _guard_source(path, sources)
            except CliError:
                if not entry.get("protected"):
                    entry["protected"] = True
                    changed = True
            else:
                if entry.get("protected") and _cession_ended(path, root):
                    del entry["protected"]
                    changed = True
        if changed:
            _write_owned_manifest(directory, owned)


class CacheCleanRefused(Exception):
    """A limpeza não provou que pode apagar a árvore do cache: nada foi apagado.

    `reason` é `unsafe` (link, junction ou reparse point, alias físico, subpasta, ou arquivo do cache que um plano usa como
    fonte), `plans_unsafe` (`plans/` linkado, irregular ou com planos demais: o mesmo código público, outra mensagem) ou
    `not_owned` (marcador, inventário ou nome de arquivo que não se provam próprios) ou `busy` (a trava do manifesto ficou
    ocupada por outro processo além do prazo, sem apagar nada). Não leva caminho nem
    mensagem: quem a traduz para o erro público é o chamador (`ui clean`, em `instance.py`, ou `cleanup_review`, aqui).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _clean_tree(root: Path, *, preserve_unproven: bool) -> dict[str, int | list[str]] | None:
    """Executa `_clean_tree_locked` com a trava do manifesto tomada do começo ao fim (provas e exclusões).

    `render full` e `render preview` gravam `.gain` e o manifesto em processos próprios, mesmo com a interface parada; só a
    trava nomeada os impede de criar arquivo entre o `os.unlink` do último derivado e o `os.rmdir` (a pasta deixaria de
    estar vazia). A trava é reentrante, então as leituras do manifesto de dentro não esperam de novo. Vencida a espera,
    levanta `CacheCleanRefused("busy")` antes de apagar qualquer coisa (o `ui clean` a traduz para `UI_CLEAN_BUSY` e
    `cleanup_review`, para `PLAYBACK_FAILED`); só a tomada da trava é traduzida, o erro do corpo segue como está.
    """
    root = Path(os.path.abspath(root))
    with ExitStack() as stack:
        try:
            stack.enter_context(_manifest_lock(root))
        except CliError as error:
            raise CacheCleanRefused("busy") from error
        return _clean_tree_locked(root, preserve_unproven=preserve_unproven)


def _clean_tree_locked(root: Path, *, preserve_unproven: bool) -> dict[str, int | list[str]] | None:
    """Núcleo único da limpeza da árvore própria: prova tudo primeiro, só depois apaga, e devolve o que apagou.

    `None` quando não há `.tmp/.review-cache`. Qualquer dúvida levanta `CacheCleanRefused` antes da primeira exclusão.
    Provas, nesta ordem: nenhum componente do caminho (nem acima de `.tmp`) é link, junction ou reparse point; a árvore só
    tem arquivos e pastas regulares e nenhuma subpasta; o marcador é um dos nossos; o plano em disco não usa arquivo do cache
    como fonte (nem por caminho nem por alias físico); o inventário é legível; cada arquivo tem o nome do formato, nenhum
    alias físico e, se está no inventário, a identidade e a cessão que registrou.

    `preserve_unproven` é a única diferença do modo estrito (`cleanup_review`): arquivo com o nome do cache, regular e sem
    alias, mas fora do inventário ou com a identidade trocada (a quarentena de `protect_validated_sources`) não se prova
    próprio, então não é apagado e também não recusa a árvore (conta em `preserved`); e o `.manifest-*.tmp` do encerramento
    forçado, nosso pelo nome, sai com os derivados. No modo estrito esses casos recusam.

    Os planos são lidos uma vez (`read_workdir_plans`, antes de olhar o cache, também sem cache): a proteção vale para a união
    das fontes da raiz e de `plans/<nome>/`; `plans/` linkado ou com mais de 100 planos recusa `unsafe`; plano ilegível ou
    `plan.json` da raiz ausente mantém a regra de só apagar o que tem identidade provada e o primeiro entra em
    `unreadable_plans` (campo que só existe quando há plano ilegível).

    Devolve `{"files", "bytes", "preserved"}` (mais `unreadable_plans`, se houver): derivados, `.part` e temporários apagados
    (marcador e inventário não contam), os bytes deles e os arquivos preservados. Sem preservados a árvore inteira some; com eles ficam os preservados e o marcador,
    e o próximo servidor segue aceitando a pasta. Falha de E/S ao apagar propaga como `OSError`, depois de provado tudo.

    ponytail: entre as provas e a exclusão o disco poderia mudar; só se confere de novo que nenhum componente virou link, e cada
    exclusão atinge o nome final, nunca o alvo de um link. Os processos do produto que gravam no cache (o servidor, parado e
    provado por resposta e por posse, e `render full`/`render preview`) são excluídos pela trava do manifesto que `_clean_tree`
    segura; o que a trava não alcança é processo alheio (antivírus, indexador, o usuário), que pode criar arquivo na pasta:
    o `os.rmdir` final falha, o marcador volta e a pasta segue reconhecida, e a próxima limpeza recusa o arquivo que não é
    nosso (`not_owned`) até alguém removê-lo. Travar a pasta com um identificador aberto sem compartilhamento de exclusão
    se isso pesar.
    ponytail: a quarentena preservada nunca é apagada por nada do produto (nem pelo teto nem pelo `ui clean`) e continua
    contando no teto; quem quiser o espaço de volta apaga o arquivo à mão (o cache é descartável), tornar o `ui clean`
    capaz de apagá-la se uma prova de propriedade melhor que o manifesto existir. Um cache de formato anterior (marcador
    antigo) com arquivo preservado mantém o marcador antigo, que o próximo servidor recusa: apagar `.tmp/.review-cache` à mão.
    """
    root = Path(os.path.abspath(root))
    # Antes de olhar o cache, até sem cache: `plans/` linkado ou com mais de 100 planos recusa a limpeza (`unsafe`).
    try:
        scan = read_workdir_plans(root)
    except CliError as error:
        raise CacheCleanRefused("plans_unsafe") from error
    target = root / ".tmp" / CACHE_DIRECTORY
    if not os.path.lexists(target):
        return None
    if has_reparse_ancestor(target):
        raise CacheCleanRefused("unsafe")
    try:
        _validate_regular_tree(target)
    except (CliError, OSError) as error:
        raise CacheCleanRefused("unsafe") from error
    marker = target / ".owner"
    known = (_MARKER, *_LEGACY_MARKERS)
    if (not is_regular_path(marker) or marker.stat().st_size not in {len(item) for item in known}
            or marker.read_bytes() not in known):
        raise CacheCleanRefused("not_owned")
    # Uma fonte pode apontar para qualquer arquivo regular, inclusive dentro de .tmp.
    # Não se apaga a árvore se algum plano do trabalho (a raiz ou `plans/<nome>/`) a usa como fonte, mesmo sem hardlink.
    plan_sources = _protected_sources(scan)
    # Com algum plano ilegível (ou sem `plan.json` na raiz), só arquivos com identidade registrada podem ser descartados.
    # ponytail: referência nova a um derivado em JSON ilegível não é inferível;
    # preservar qualquer arquivo sem identidade comprovada até o plano voltar a ser legível.
    plans_known = _known_sources(scan) is not None
    for candidate in plan_sources:
        try:
            inside = os.path.commonpath((os.path.normcase(str(target)), os.path.normcase(str(candidate)))) == os.path.normcase(str(target))
        except ValueError:
            inside = False
        if inside:
            raise CacheCleanRefused("unsafe")
    try:
        owned = _owned_manifest(target)
    except CliError as error:
        raise CacheCleanRefused("not_owned") from error
    deletable: list[tuple[Path, int]] = []
    preserved = 0
    for directory, _, files in os.walk(target, followlinks=False):
        if Path(directory) != target:
            raise CacheCleanRefused("unsafe")
        for name in sorted(files):
            leftover = preserve_unproven and fnmatch.fnmatchcase(name, _MANIFEST_LEFTOVER)
            if name not in (".owner", _MANIFEST) and _CACHE_FILE.fullmatch(name) is None and not leftover:
                raise CacheCleanRefused("not_owned")
            item = Path(directory) / name
            info = item.stat()
            try:
                _guard_source(item, plan_sources)
            except CliError as error:
                raise CacheCleanRefused("unsafe") from error
            if info.st_nlink != 1:
                raise CacheCleanRefused("unsafe")
            if name in (".owner", _MANIFEST):
                continue  # saem por último, depois dos derivados
            if leftover:
                deletable.append((item, info.st_size))
                continue
            entry = owned.get(name)
            if entry is None or (info.st_dev, info.st_ino) != (entry["device"], entry["inode"]):
                if preserve_unproven:
                    preserved += 1
                    continue
                raise CacheCleanRefused("not_owned")
            # A marca de cessão só vale enquanto um plano pode usar o arquivo: com todos os planos legíveis (`plans_known`)
            # e sem o arquivo (a `_guard_source` acima já recusou o que eles usam) a marca que ficou no manifesto é velha.
            if entry.get("protected") and not plans_known:
                raise CacheCleanRefused("unsafe")
            if not plans_known and entry["sha256"] is not None and sha256_file(item) != entry["sha256"]:
                raise CacheCleanRefused("not_owned")
            deletable.append((item, info.st_size))
    if has_reparse_ancestor(target):
        raise CacheCleanRefused("unsafe")
    removed_bytes = 0
    for item, size in deletable:
        os.unlink(item)
        removed_bytes += size
    if os.path.lexists(target / _MANIFEST):
        os.unlink(target / _MANIFEST)
    if preserved == 0:
        # O marcador sai por último e volta se o `os.rmdir` falha (arquivo de processo alheio na pasta, por exemplo):
        # sem ele `_cache_directory` recusa a pasta e o `ui clean` seguinte responde `not_owned`, inutilizando o cache.
        original = marker.read_bytes()
        os.unlink(marker)
        try:
            _rmdir_settling(target)
        except OSError:
            # `xb` cria exclusivo e falha se o nome já existe (link posto no lugar do `.owner` não é seguido nem truncado);
            # qualquer falha daqui fica em segundo plano e quem propaga é o `OSError` do `rmdir`, sem mascará-lo.
            try:
                with marker.open("xb") as restored:
                    restored.write(original)
            except OSError:
                pass
            raise
    report = {"files": len(deletable), "bytes": removed_bytes, "preserved": preserved}
    if scan.unreadable:
        report["unreadable_plans"] = list(scan.unreadable)
    return report


def cleanup_review(root: Path) -> None:
    """Remove a árvore própria no modo estrito: qualquer arquivo sem prova de propriedade recusa a árvore inteira.

    É o descarte do cache de formato anterior (`_cache_directory`): recusa com o erro de reprodução e não apaga nada. O
    `ui clean` usa `clean_review_cache`, que tem erros próprios e tolera a quarentena.

    Toda recusa daqui é `PLAYBACK_FAILED`, inclusive a de árvore com link ou junction por dentro: a phase 8 respondia
    `WORKDIR_INVALID` nesse caso (vinha de `_validate_regular_tree`), e a única consequência é o código do erro do pedido
    que abre a revisão sobre um cache antigo adulterado, que continua sem apagar nada e sem caminho na mensagem.
    """
    try:
        _clean_tree(root, preserve_unproven=False)
    except CacheCleanRefused as error:
        raise playback.playback_failed() from error


def clean_review_cache(root: Path) -> dict[str, int | list[str]] | None:
    """Limpeza do `ui clean`: apaga o conteúdo próprio do cache da revisão e devolve `{"files", "bytes", "preserved"}`.

    Acrescenta `unreadable_plans` (caminhos relativos) só quando algum `plan.json` do trabalho está ilegível: o que não tem
    identidade provada fica, o resto sai, e o aviso segue no envelope. `None` sem cache (a limpeza é idempotente), mas
    `plans/` inseguro recusa até sem cache. Recusa com `CacheCleanRefused` sem apagar nada; a quarentena é preservada e
    contada, e falha de E/S propaga como `OSError`. Só pode rodar com a interface do trabalho parada (ver `_clean_tree`).
    """
    return _clean_tree(root, preserve_unproven=True)


@dataclass
class _Request:
    """Um pedido HTTP de janela em preparo; uma página pode ter vários para a mesma janela.

    `stop` encerra a vigia da conexão; `abandoned` e `finished` impedem que a mesma saída conte duas vezes.
    """
    key: tuple[str, str, str, str, int]
    token: str
    priority: str
    abandoned: bool = False
    finished: bool = False
    stop: threading.Event = field(default_factory=threading.Event)


@dataclass
class Lease:
    """Uso por página, atrelado ao cookie e à versão efetivamente exibida.

    `cursor` é o quadro que a página diz estar vendo (a abertura, cada pedido de janela do cursor e cada consulta de
    `status` o movem): é em volta dele que a pré-carga ordena o episódio. `cursor_at` é quando ele mudou pela última vez
    (relógio do gerenciador), para a pré-carga deixar a janela do cursor ao pedido do navegador (`PRELOAD_CURSOR_GRACE_S`).

    `plan` é o plano que a página exibe: `None` é a raiz (a 2.3.0) e um nome é `plans/<nome>/`. Ele escolhe de qual plano
    vem a versão vigente que o vínculo confere (`ReviewManager.require_current`) e quais planos o cache e a pré-carga tratam
    como exibidos; o `snapshot` continua sendo a versão que a página abriu.
    """
    token: str
    session: Session
    snapshot: PlanSnapshot
    resolution: str
    first_frame: int
    last_seen: float
    cursor: int = 0
    cursor_at: float = 0.0
    plan: str | None = None


@dataclass(frozen=True)
class _EpisodeWindow:
    """Uma janela nominal do episódio: onde ela está na grade, a chave de conteúdo do cache e as fontes que ela lê."""
    first: int
    end: int
    content: str
    needed: tuple[str, ...]


@dataclass(frozen=True)
class _Episode:
    """As janelas da montagem inteira de uma versão do plano numa resolução, calculadas uma vez e reaproveitadas."""
    rate: Fraction
    total: int
    windows: tuple[_EpisodeWindow, ...]


@dataclass
class _AudioEntry:
    """Áudio contínuo publicado (ou adotado de uma execução anterior) no cache, indexado pela chave de conteúdo.

    `index` (mapa dos fragmentos, lido do arquivo) e `verified` (identidade do arquivo no instante em que o SHA-256 foi
    conferido) são preenchidos na primeira entrega depois de publicar ou adotar: o mapa custa ~50 ms por episódio e o SHA-256
    cresce com o arquivo, então as entregas seguintes só reconferem se tamanho, data ou numeração do arquivo mudaram.
    """
    path: Path
    codec: str
    sha256: str
    priming: int
    used: float
    index: AudioIndex | None = None
    verified: tuple[int, int, int, int] | None = None


@dataclass
class _GainEntry:
    """Ganho de normalização indexado pela chave do áudio: o arquivo, o valor lido e a identidade em que foi conferido.

    O valor fica em memória para a consulta de estado (a cada segundo) não reler o disco; `verified` (dispositivo, inode,
    tamanho e `mtime_ns`) é a identidade em que o conteúdo foi provado, e qualquer mudança nela refaz a leitura com prova.
    """
    path: Path
    gain: loudness.LoudnessGain
    used: float
    verified: tuple[int, int, int, int]


@dataclass
class AudioDelivery:
    """O que a rota entrega do áudio persistido a partir de um cursor: cabeçalhos e os bytes (`chunks`).

    `silent` é o cursor depois do último pacote (a rota responde 204). Sem `silent`, o corpo é a inicialização (`ftyp` e `moov`)
    seguida dos fragmentos desde o pré-roll até o último; `length` é o tamanho exato dele. Só vale dentro do `with` de
    `ReviewManager.open_audio`, que mantém o arquivo aberto e protegido do descarte.
    """
    silent: bool
    codec: str
    priming: int
    length: int = 0
    _source: object = None
    _ranges: tuple[tuple[int, int], ...] = ()

    def chunks(self):
        """Os bytes do corpo em blocos de 64 KiB; arquivo que encurtou depois da conferência levanta `OSError`."""
        for start, end in self._ranges:
            self._source.seek(start)
            remaining = end - start
            while remaining:
                data = self._source.read(min(65536, remaining))
                if not data:
                    raise OSError("o áudio persistido encurtou")
                remaining -= len(data)
                yield data


class ReviewManager:
    """Compartilha cada janela entre vínculos da mesma sessão, com publicação atômica, e pré-carrega o episódio.

    Responde ao navegador (`open`, `video`, `start_audio`, `status`, `close`) e, com `preload=True`, mantém a fila que
    prepara em segundo plano o episódio inteiro em volta do cursor (`_preload_pass`). Seções, nesta ordem: cache
    persistente e adoção (`_adopt_persisted`, `_publish_owned`, descarte), vínculos (`open`, `get`, `close`), vagas e
    espera (`_start_when_free`), proxies automáticos (`_schedule_proxy`, `_build_proxy`), pré-carga (`note_cursor` a
    `status`) e a janela de vídeo (`video`, `_render_window`).
    """

    def __init__(self, root: Path, *, current: Callable[[], PlanSnapshot],
                 current_of: Callable[[str], PlanSnapshot] | None = None,
                 clock: Callable[[], float] = time.monotonic, preload: bool = False,
                 log: Callable[[str], None] | None = None) -> None:
        self.root = root
        # `current` é a versão vigente do plano da raiz (o que `ReviewManager(root, current=...)` sempre significou);
        # `current_of(nome)` é a de um plano de `plans/<nome>/`, que o servidor fornece. Sem ela só a raiz tem revisão.
        self._current = current
        self._current_of = current_of
        self._clock = clock
        # Log do servidor, só para linhas seguras (tipo da exceção, nunca caminho, token nem mensagem); serve às falhas
        # inesperadas de segundo plano, a da pré-carga e a do teto do cache (`_log_failure`).
        self._log = log or (lambda line: None)
        self._failure_logged: dict[str, float] = {}
        self._lock = threading.RLock()
        self._leases: dict[str, Lease] = {}
        self._jobs: dict[tuple[str, str, str, str, int], threading.Event] = {}
        self._job_users: dict[tuple[str, str, str, str, int], dict[str, str]] = {}
        self._foreground: set[tuple[str, str, str, str, int]] = set()
        # Janelas publicadas, por chave de conteúdo (`live.review_window_key`): (arquivo, codec, checksum, uso).
        self._paths: dict[str, tuple[Path, str, str, float]] = {}
        self._auto: dict[tuple[str, int, int], tuple[Path, str, float]] = {}
        self._auto_jobs: dict[tuple[str, int, int], tuple[Session, str, threading.Event]] = {}
        # Áudio contínuo do episódio (phase 9, passo 8b), por chave de conteúdo (`live.review_audio_key`): o publicado, o job de
        # pré-carga que o codifica (um por chave), quando tentar de novo uma chave que falhou e a chave de cada versão do plano.
        self._audio: dict[str, _AudioEntry] = {}
        self._audio_jobs: dict[str, tuple[Session, str, threading.Event]] = {}
        self._audio_retry_at: dict[str, float] = {}
        self._audio_keys: dict[tuple[str, str], str | None] = {}
        # Ganho estático de normalização (phase 15), por chave do áudio: o medido e provado, o job que o mede (um por chave,
        # primeira tarefa da pré-carga) e quando tentar de novo uma chave cuja medição falhou.
        self._gains: dict[str, _GainEntry] = {}
        self._gain_jobs: dict[str, tuple[Session, str, threading.Event]] = {}
        self._gain_retry_at: dict[str, float] = {}
        self._gain_plans: dict[str, str | None] = {}  # chave do ganho -> plano a que a medição em curso serve
        # Andamento da medição em curso por chave de ganho, de 0 a 1 (S4): só cresce, e some quando a medição termina.
        self._gain_progress: dict[str, float] = {}
        # Ganho provisório da medição em curso por chave (UI-04, 2.23.0): a estimativa no PCM, servida no áudio ao vivo
        # enquanto o AAC confirma. Só em memória (nunca vai ao `.gain` nem ao áudio persistido) e some com o job.
        self._gain_provisional: dict[str, float] = {}
        self._active_paths: dict[Path, int] = {}
        # Janelas que `video()` acabou de devolver, até quando (relógio do gerenciador) valem como "em uso" para o descarte.
        self._served_until: dict[Path, float] = {}
        self._retired_paths: set[Path] = set()
        self._readers = 0
        self._storage_error: CliError | None = None
        self._last_sources: tuple[Path, ...] = ()
        self._requests: dict[tuple[str, str, str, str, int], list[_Request]] = {}
        self._cursor_waiters: dict[str, int] = {}
        # Jobs de fundo que esperam vaga com uma posição na fila (janelas): `kind -> (sessão, posição atual)`.
        self._bg_waiting: dict[str, tuple[Session, Callable[[], int]]] = {}
        # Fase de cada job de janela em andamento: ausente = ainda prepara o render ou espera vaga (nada codificado a
        # perder, mas o preparo do render, `live.prepare_review_video`, já foi pago e se perde se o job sair: o ffprobe
        # dele levou 0,12 a 0,33 s por janela no S04E41, medido no passo 4b); "encoding" = FFmpeg vivo; "finishing" =
        # FFmpeg terminou e a janela está sendo validada e publicada (marcada antes de devolver a vaga, para a pré-carga
        # nunca a escolher como vítima).
        self._phase: dict[tuple[str, str, str, str, int], str] = {}
        # GPU (phase 9, passo 4): detecção lazy e única por gerenciador, e a pausa depois de uma falha.
        self._gpu_lock = threading.Lock()
        self._gpu_detected: bool | None = None
        self._gpu_blocked_until = 0.0
        # Pré-carga do episódio (phase 9, passo 5): ligada só pelo servidor; o gerenciador usado direto (testes, bench
        # de janela) prepara exatamente o que lhe pedem.
        self._preload = preload
        self._preload_thread: threading.Thread | None = None
        self._preload_stop = threading.Event()
        self._preload_wake = threading.Event()
        self._preloading: set[tuple[str, str, str, str, int]] = set()
        self._preload_dropped: set[tuple[str, str, str, str, int]] = set()
        self._preload_retry_at: dict[str, float] = {}
        self._episodes: dict[tuple[str, str, str], _Episode] = {}
        # Índice de pacotes das fontes (`live.build_packet_index`): uma thread por vez indexa as fontes de vídeo que a versão
        # exibida lê, e uma fonte que falhou só é tentada de novo depois de `PRELOAD_RETRY_S`.
        self._index_thread: threading.Thread | None = None
        self._index_retry_at: dict[str, float] = {}
        self._adopt_persisted()

    def _adopt_persisted(self) -> None:
        """Indexa o cache que uma execução anterior deixou em `.tmp/.review-cache` e descarta o que ficou pela metade.

        Para cada entrada do manifesto, só o que se prova próprio entra no índice (`_paths`, por chave de
        conteúdo, `_audio`, pela chave do áudio, e `_auto`, por validade da fonte): arquivo regular, sem alias físico nem link em nenhum
        componente, nome do formato, com os metadados exatos que o manifesto valida. O checksum não é
        recalculado aqui (um cache de dezenas de gigabytes atrasaria a abertura): é conferido ao servir
        (`_valid_cached_file`), então derivado corrompido nunca sai como válido, e é refeito.
        - `.part` (encerramento forçado, que não roda os `finally`) é apagado se a identidade registrada
          confere e nunca é indexado nem servido; o temporário do manifesto (`.manifest-*.tmp`) também, e os dois
          só se não forem fonte do plano (`_guard_source`).
        - Entrada de `.part` cujo arquivo sumiu pode ter virado, pela renomeação da publicação, um `.mp4` ou `.m4a`
          ainda sem registro (queda antes de `_record_owned`): com a identidade registrada, ele é descartado e refeito.
        - Entrada cujo arquivo sumiu é esquecida. Identidade diferente da registrada (a numeração de arquivo do
          volume pode não sobreviver a um reinício) com o checksum íntegro é atualizada; com checksum diferente,
          ou `.part` com identidade diferente, o arquivo fica em quarentena: sai do manifesto e do índice e
          permanece no disco, nem servido nem apagado. É a mesma quarentena que `protect_validated_sources` faz
          em execução (vigia do plano e exclusões); sair do manifesto é o que evita que a entrada duvidosa bloqueie
          a publicação do plano ou a exclusão das outras.
        Qualquer recusa de segurança (marcador desconhecido, manifesto inválido, cache da phase 8 que não se
        prova próprio) adota nada e deixa o erro voltar no primeiro pedido, que passa por `_cache_directory`.

        ponytail: o manifesto não é assinado e um arquivo adotado não é revalidado com o FFprobe (só o checksum é
        conferido ao servir), então quem consegue escrever em `.tmp` consegue plantar uma janela; esse modelo de
        ameaça já é o do `plan.json` e das fontes (mesmo usuário, máquina própria), assinar o manifesto se a
        interface passar a rodar em área compartilhada.
        ponytail: duas interfaces vivas no mesmo trabalho só existem hoje se alguém inicia o servidor direto por
        `python -m editor.ui.server` com outro já vivo (a trava de ciclo de vida só cobre `ui start` e `ui clean`; `ui start`,
        `ui stop` e `ui clean` usam a posse do servidor, mutex e mapeamento `-data` em `instance.py`, para achar o servidor sem
        o registro, e `ui start` com o registro apagado encerra o órfão provado antes de subir o novo, mas nada impede esse
        segundo servidor direto); uma pode apagar o `.part` em preparo da outra, o que só obriga a janela a ser refeita.
        ponytail: o manifesto único é reescrito inteiro a cada publicação (cerca de 300 bytes por janela),
        trocar por segmentos ou um registro incremental acima de uns 10 mil derivados.
        """
        directory = self.root / ".tmp" / CACHE_DIRECTORY
        try:
            if not os.path.lexists(directory):
                return
            with self._lock, _manifest_lock(self.root):
                directory = _cache_directory(self.root)
                sources = _plan_sources(self.root) + self._last_sources
                for leftover in directory.glob(_MANIFEST_LEFTOVER):
                    # Gravação do manifesto interrompida pelo encerramento forçado: o temporário é nosso pelo
                    # nome, e deixá-lo faria a limpeza recusar a árvore por arquivo desconhecido. Só sai depois da
                    # guarda de fonte, como o `.part` e o temporário do `_write_owned_manifest`: o nome não prova que
                    # o plano não o usa, e fonte do plano nunca é apagada.
                    try:
                        if is_regular_path(leftover) and leftover.stat().st_nlink == 1:
                            _guard_source(leftover, sources)
                            leftover.unlink()
                    except (CliError, OSError):
                        pass  # É fonte do plano (ou não se lê): fica onde está.
                owned = _owned_manifest(directory)
                changed = False
                adopted: list[tuple[int, str, dict, Path]] = []
                for name, entry in list(owned.items()):
                    path = directory / name
                    if not os.path.lexists(path):
                        if not entry.get("protected"):
                            if name.endswith(".part"):
                                self._discard_unrecorded_publication(path, entry, owned, sources)
                            del owned[name]
                            changed = True
                        continue
                    if not is_regular_path(path) or path.stat().st_nlink != 1:
                        continue
                    info = path.stat()
                    same = (info.st_dev, info.st_ino) == (entry["device"], entry["inode"])
                    if entry.get("protected"):
                        continue
                    if name.endswith(".part"):
                        try:
                            if not same:
                                raise OSError
                            _guard_source(path, sources)
                            path.unlink()
                        except (CliError, OSError):
                            pass  # Não se prova próprio (ou é fonte do plano): fica no disco, fora do manifesto.
                        del owned[name]
                        changed = True
                        continue
                    if entry.get("kind") not in ("window", "proxy", "audio", "gain"):
                        continue
                    if not same:
                        if sha256_file(path) != entry["sha256"]:
                            del owned[name]
                            changed = True
                            continue
                        entry["device"], entry["inode"] = info.st_dev, info.st_ino
                        changed = True
                    adopted.append((info.st_mtime_ns, name, entry, path))
                if changed:
                    _write_owned_manifest(directory, owned)
                # Do mais antigo ao mais novo, para o descarte (teto e pressão) começar pelo menos recente de cada grupo.
                for _, _, entry, path in sorted(adopted, key=lambda item: item[0]):
                    if entry["kind"] == "window":
                        self._paths[entry["key"]] = (path, entry["codec"], entry["sha256"], self._clock())
                    elif entry["kind"] == "audio":
                        self._audio[entry["key"]] = _AudioEntry(path, entry["codec"], entry["sha256"], entry["priming"],
                                                                self._clock())
                    elif entry["kind"] == "gain":
                        # Só entra no índice o valor que passa por `decode_gain`; o inválido fica no disco, é substituído
                        # pela próxima gravação (`gain_cache_store`) e não é servido.
                        gain = loudness.decode_gain(path.read_bytes()) if path.stat().st_size <= loudness.GAIN_FILE_MAX_BYTES else None
                        if gain is not None:
                            info = path.stat()
                            self._gains[entry["key"]] = _GainEntry(
                                path, gain, self._clock(), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
                    else:
                        source = entry["source"]
                        self._auto[(source["path"], source["size"], source["mtime_ns"])] = (
                            path, entry["sha256"], self._clock())
        except (CliError, OSError):
            return

    @staticmethod
    def _discard_unrecorded_publication(part: Path, entry: dict, owned: dict[str, dict], sources: tuple[Path, ...]) -> None:
        """Descarta o derivado que uma queda deixou entre a renomeação do `.part` e o registro do destino.

        `part` já não existe, mas o manifesto ainda o registra: se um `.mp4` ou `.m4a` do mesmo nome-base, fora do
        manifesto, tem exatamente a identidade registrada (e um único link), é o `.part` renomeado, sem as chaves do índice
        para ser servido. Sai do disco e é refeito, o que mantém o `ui clean` sem arquivo duvidoso a recusar ou preservar.
        Melhor esforço: não se prova (identidade, link, fonte do plano) e o arquivo fica onde está, em quarentena.
        """
        for suffix in (".mp4", ".m4a"):
            sibling = part.with_suffix(suffix)
            if sibling.name in owned or not os.path.lexists(sibling):
                continue
            try:
                info = sibling.stat()
                if (is_regular_path(sibling) and info.st_nlink == 1
                        and (info.st_dev, info.st_ino) == (entry["device"], entry["inode"])):
                    _guard_source(sibling, sources)
                    sibling.unlink()
            except (CliError, OSError):
                pass

    def _guard_unlink(self, path: Path) -> None:
        """Protege fontes atuais, último snapshot e identidades cedidas no manifesto."""
        try:
            snapshot = self._current()
        except CliError:
            snapshot = None
        if snapshot is not None:
            protect_validated_sources(self.root, snapshot.validation["sources"])
            self._last_sources = tuple(Path(str(record["path"])) for record in snapshot.validation["sources"])
        # Fonte de qualquer plano nunca sai: a união dos planos em disco (`_plan_sources`), a da última abertura e as de
        # todos os vínculos vivos, para um plano de `plans/` exibido continuar protegido mesmo que `plans/` deixe de ser lido.
        shown = tuple(Path(str(record["path"])) for lease in tuple(self._leases.values())
                      for record in lease.snapshot.validation["sources"])
        _guard_source(path, _plan_sources(self.root) + self._last_sources + shown)
        info = path.stat()
        for entry in _owned_manifest(path.parent).values():
            if entry.get("protected") and (info.st_dev, info.st_ino) == (entry["device"], entry["inode"]):
                raise playback.playback_failed()

    def _unlink_created(self, path: Path, identity: os.stat_result) -> None:
        """Remove somente a identidade criada por este job, após a barreira comum de fontes."""
        if not os.path.lexists(path):
            return
        if has_reparse_ancestor(path.parent) or not is_regular_path(path):
            raise playback.playback_failed()
        info = path.stat()
        if (info.st_dev, info.st_ino) != (identity.st_dev, identity.st_ino) or info.st_nlink != 1:
            raise playback.playback_failed()
        self._guard_unlink(path)
        path.unlink()

    def _publish_owned(self, temporary: Path, digest: str, identity: os.stat_result, meta: dict) -> Path:
        """Publica e registra juntos; falha desfaz apenas o destino de identidade comprovada.

        `meta` (tipo, chave de índice e codec ou validade da fonte) vai ao manifesto na mesma escrita que
        registra o destino e tira o `.part`, e é o que permite a um servidor novo indexar o arquivo.

        A publicação é uma renomeação do `.part` (atômica no volume): o arquivo nunca tem dois nomes, então uma queda
        no meio (o `taskkill /F` do `ui stop` não roda os `finally`) não deixa `st_nlink == 2`, que a reabertura pula e o
        `ui clean` recusa como alias. O pior caso é o destino sem registro e o `.part` ainda registrado, que
        `_adopt_persisted` descarta pela identidade. Destino existente não é substituído: no Windows o `os.rename`
        já o recusa, de forma atômica; no POSIX o `os.rename` sobrescreve, e só o `os.path.lexists` prévio protege, dentro
        do processo, porque roda sob a trava do gerenciador, que serializa as publicações.
        ponytail: entre processos a conferência no POSIX é check-then-act, com risco baixo porque o nome do `.part` é
        aleatório de 128 bits; trocar por uma primitiva sem sobrescrita (por exemplo `os.link` seguido de `unlink`)
        se outro processo passar a publicar no mesmo cache.
        ponytail: se um leitor externo (antivírus) segura o `.part` aberto, o `rename` do Windows falha e a janela é
        refeita, o que o `os.link` evitava; tratar com nova tentativa curta se a medição mostrar janelas refeitas por isso.
        """
        info = temporary.stat()
        if (info.st_dev, info.st_ino, info.st_nlink) != (identity.st_dev, identity.st_ino, 1):
            raise playback.playback_failed()
        destination = temporary.with_suffix(".m4a" if meta.get("kind") == "audio" else ".mp4")
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, "destino já publicado", str(destination))
        self._storage_retry(lambda: os.rename(temporary, destination))
        try:
            self._storage_retry(lambda: _record_owned(destination, digest, meta, drop=(temporary.name,)))
        except BaseException:
            self._unlink_created(destination, identity)
            raise
        return destination

    def _settle_if_unused(self) -> None:
        """Sem vínculo, job nem envio HTTP, esquece o erro de armazenamento; o cache em disco e o índice ficam.

        Na phase 8 era aqui que a árvore inteira era apagada. Desde a phase 9 o cache persiste ao fechar a última
        página e ao parar o servidor: reabrir no dia seguinte não repete os minutos de preparo.
        """
        if (not self._leases and not self._jobs and not self._auto_jobs and not self._audio_jobs and not self._gain_jobs
                and not self._readers):
            self._storage_error = None

    def _pin_served(self, path: Path) -> None:
        """Marca `path` como servido agora: nenhum descarte o leva por `SERVED_WINDOW_GRACE_S`; chamar com a trava."""
        now = self._clock()
        for old in [name for name, until in self._served_until.items() if until <= now]:
            del self._served_until[old]
        self._served_until[path] = now + SERVED_WINDOW_GRACE_S

    def _reading(self, path: Path) -> bool:
        """Um envio lê `path`, ou `video()` o devolveu há pouco e `open_video` ainda pode abri-lo; chamar com a trava."""
        return bool(self._active_paths.get(path, 0)) or self._served_until.get(path, 0.0) > self._clock()

    def _episode(self, lease: Lease) -> _Episode | None:
        """Janelas da montagem inteira na versão e na resolução do vínculo (ver `_episode_of`)."""
        return self._episode_of(lease.snapshot, lease.resolution)

    def _displayed(self) -> tuple[set[str], set[tuple[str, int, int]], set[str]]:
        """O que a versão exibida usa: chaves de conteúdo das janelas, validade (caminho, tamanho, `mtime_ns`) das fontes
        de vídeo, de onde saem os proxies, e as chaves do áudio contínuo. Chamar com a trava do manager.

        União sobre cada vínculo vivo: a versão que a página exibe e, se o plano dela já mudou e a página ainda vai
        recarregar, a vigente do plano dela na mesma resolução (é o que ela pedirá em seguida). Só os planos exibidos por
        algum vínculo contam: a vigente da raiz não protege nada enquanto só um plano de `plans/` é exibido (phase 12, A14),
        o que deixa o teto e a pressão descartarem derivados da raiz; nunca a fonte de nenhum plano, que a barreira de
        `_guard_unlink` protege pela união de todos eles. Episódio que não se calcula (fonte que sumiu) não contribui:
        nenhuma janela dele pode ser servida mesmo.
        """
        windows: set[str] = set()
        sources: set[tuple[str, int, int]] = set()
        audios: set[str] = set()
        seen: set[tuple[str, str, str]] = set()
        for lease in self._leases.values():
            current = self._current_or_none(lease.plan)
            for snapshot in (lease.snapshot, current):
                if snapshot is None:
                    continue
                memo = (snapshot.plan_sha256, snapshot.sources_fingerprint, lease.resolution)
                if memo in seen:
                    continue
                seen.add(memo)
                episode = self._episode_of(snapshot, lease.resolution)
                if episode is not None:
                    windows.update(window.content for window in episode.windows)
                audio_key = self._audio_key_of(snapshot)
                if audio_key is not None:
                    audios.add(audio_key)
                for record in snapshot.validation["sources"]:
                    if record.get("kind") == "video":
                        try:
                            sources.add(self._source_key(record))
                        except OSError:
                            continue
        return windows, sources, audios

    def _eviction_candidates(self, order: tuple[str, ...], *, keep: Path | None = None
                             ) -> list[tuple[str, object, Path]]:
        """Derivados descartáveis na ordem de `order`, como `(tipo, chave do índice, caminho)`; chamar com a trava.

        Cada grupo de `order` (`CEILING_DISCARD_ORDER` e `PRESSURE_DISCARD_ORDER`) vai das menos usadas recentemente
        para as mais; a ordenação é estável, então empate de relógio mantém a ordem do índice (a da adoção, do mais
        antigo ao mais novo). Nunca entra o que um render ou um envio está lendo, nem o que `video()` devolveu há pouco
        (`_reading`), nem `keep`, o derivado que acabou de ser publicado. O que o índice não conhece (quarentena,
        `.part`, entrada cedida e ainda não reindexada) não é candidato: só se descarta o que foi publicado por este
        gerenciador ou adotado com prova.
        """
        used_windows, used_sources, used_audio = self._displayed()
        groups: dict[str, list[tuple[float, str, object, Path]]] = {name: [] for name in order}
        for key, value in self._paths.items():
            name = "displayed_windows" if key in used_windows else "unused_windows"
            if name in groups:
                groups[name].append((value[3], "window", key, value[0]))
        for key, audio in self._audio.items():
            name = "displayed_audio" if key in used_audio else "unused_audio"
            if name in groups:
                groups[name].append((audio.used, "audio", key, audio.path))
        for key, value in self._auto.items():
            name = "displayed_proxies" if key in used_sources else "unused_proxies"
            if name in groups:
                groups[name].append((value[2], "proxy", key, value[0]))
        for key, gain in self._gains.items():
            # O ganho tem a chave do áudio: a versão exibida que usa o áudio usa o ganho.
            name = "displayed_gains" if key in used_audio else "unused_gains"
            if name in groups:
                groups[name].append((gain.used, "gain", key, gain.path))
        candidates: list[tuple[str, object, Path]] = []
        for name in order:
            for _, kind, key, path in sorted(groups[name], key=lambda item: item[0]):
                if path != keep and not self._reading(path):
                    candidates.append((kind, key, path))
        return candidates

    def _evict_one(self, kind: str, key: object, path: Path) -> bool:
        """Descarta um candidato e o tira do índice; falso se está sendo lido, não é próprio, é fonte ou não sai.

        O que um render ou um envio lê (ou `video()` devolveu há pouco) fica onde está, no índice e sem marca de
        aposentadoria: `_retire_path` adiaria a exclusão para o fim da leitura e devolveria sem apagar, o que não é
        "descartado". A recusa (`CliError` de `_retire_path`: cedido como fonte, quarentena, alias físico, identidade
        trocada; ou `OSError` ao apagar) deixa o arquivo intacto e no índice, e o chamador tenta o próximo candidato
        em vez de desistir. A marca de aposentadoria de `_retire_path` é desfeita, como em `_discard_unservable`, para um
        leitor que termine depois não tentar apagá-lo de novo.
        """
        if self._reading(path):
            return False
        try:
            self._retire_path(path)
        except (CliError, OSError):
            self._retired_paths.discard(path)
            return False
        {"window": self._paths, "proxy": self._auto, "audio": self._audio, "gain": self._gains}[kind].pop(key, None)
        return True

    def _evict_inactive(self) -> bool:
        """Descarta um derivado sob pressão de disco real (uma escrita sem espaço), na ordem de `PRESSURE_DISCARD_ORDER`.

        Tenta cada candidato até um sair e devolve falso se nenhum pôde, o que leva a escrita ao erro seguro de falta de
        espaço, sem publicar nada parcial (A9). Um candidato recusado não interrompe o descarte (registro da cessão que
        nunca expira): o próximo é tentado.
        """
        for kind, key, path in self._eviction_candidates(PRESSURE_DISCARD_ORDER):
            if self._evict_one(kind, key, path):
                return True
        return False

    def _enforce_ceiling(self, keep: Path) -> None:
        """Depois de publicar `keep`, devolve o cache ao teto por trabalho (A8) na ordem de `CEILING_DISCARD_ORDER`.

        Só age acima do teto (`REVIEW_CACHE_CEILING_BYTES`, contando a quarentena e os `.part` em preparo) e para assim que
        o cache cabe. Candidato recusado é pulado. Se só resta o que a versão exibida usa, o cache fica acima do teto e
        nada disso é apagado. Nenhuma falha daqui chega a quem publicou (o derivado já está publicado e indexado): erro de
        disco ou de segurança (`CliError`, `OSError`) só encerra a tentativa, e qualquer outra falha também, mas com uma
        linha segura no log do servidor (só o tipo, `_log_failure`), porque indicaria defeito do próprio descarte.

        ponytail: o teto é suave para o que a versão exibida usa, então um episódio cujas janelas e proxies passem de
        30 GiB o excede (a pressão de disco real segue como barreira e a escrita falha com erro seguro); recusar a
        publicação, com recuo da pré-carga, se um episódio assim existir. Janela cuja cessão como fonte terminou só
        volta ao índice na próxima adoção.
        """
        with self._lock:
            try:
                used = _cache_bytes(keep.parent)
                if used <= REVIEW_CACHE_CEILING_BYTES:
                    return
                for kind, key, path in self._eviction_candidates(CEILING_DISCARD_ORDER, keep=keep):
                    if used <= REVIEW_CACHE_CEILING_BYTES:
                        return
                    try:
                        size = path.stat().st_size
                    except OSError:
                        continue
                    if self._evict_one(kind, key, path):
                        used -= size
            except (CliError, OSError):
                return
            except Exception as error:  # noqa: BLE001 - o derivado já foi publicado: higiene do cache nunca derruba o pedido
                self._log_failure(f"ui: falha inesperada ao aplicar o teto do cache ({type(error).__name__})")

    def _storage_retry(self, operation):
        """Repete uma operação sem espaço depois de descartar um derivado (`_evict_inactive`); sem nada, erro seguro."""
        while True:
            try:
                return operation()
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise
                with self._lock:
                    if not self._evict_inactive():
                        raise CliError(code="PLAYBACK_FAILED", message="Não há espaço suficiente para preparar a revisão.",
                                       exit_code=EXIT_CODES["OPERATION"]) from error

    def _has_users(self, lease: Lease) -> bool:
        """Um job continua necessário enquanto qualquer página usa a mesma versão e resolução."""
        return any(item.session is lease.session and item.snapshot.plan_sha256 == lease.snapshot.plan_sha256
                   and item.snapshot.sources_fingerprint == lease.snapshot.sources_fingerprint
                   and item.resolution == lease.resolution and self._clock() - item.last_seen <= SESSION_ACTIVE_S
                   for item in self._leases.values())

    def _current_for(self, plan: str | None) -> PlanSnapshot:
        """Versão vigente (atual e estável) do plano exibido: a raiz sem nome, `plans/<nome>/` com ele.

        Plano que o servidor já não acompanha (saiu de `plans/`) ou sem `current_of` é `PLAN_INVALID`, como o plano que
        mudou: a página recarrega em vez de seguir tocando um plano que não existe mais.
        """
        if plan is None:
            return self._current()
        if self._current_of is None:
            raise CliError(code="PLAN_INVALID", message="O plano mudou. Recarregue a revisão.",
                           exit_code=EXIT_CODES["STATE"])
        return self._current_of(plan)

    def _current_or_none(self, plan: str | None) -> PlanSnapshot | None:
        """A vigente do plano, ou `None` quando ele está inválido, carregando ou saiu do trabalho."""
        try:
            return self._current_for(plan)
        except CliError:
            return None

    def require_current(self, lease: Lease) -> None:
        """Recusa fonte ou plano que mudaram, inclusive antes de a vigia publicar novo estado.

        Compara com a vigente do plano do próprio vínculo (`lease.plan`): uma página em `plans/a` nunca é conferida, nem
        servida, com a versão da raiz ou de outro plano.
        """
        snapshot = self._current_for(lease.plan)
        if (snapshot.plan_sha256 != lease.snapshot.plan_sha256
            or snapshot.sources_fingerprint != lease.snapshot.sources_fingerprint):
            raise CliError(code="PLAN_INVALID", message="O plano mudou. Recarregue a revisão.",
                           exit_code=EXIT_CODES["STATE"])

    def open(self, session: Session, snapshot: PlanSnapshot, resolution: str, start: float,
             plan: str | None = None) -> dict[str, object]:
        """Abre um vínculo para a versão validada de um plano (`plan`: `None` é a raiz) e informa a grade exata ao navegador."""
        target = os.path.normcase(os.path.abspath(self.root / ".tmp" / CACHE_DIRECTORY))
        for source in snapshot.validation["sources"]:
            candidate = os.path.normcase(os.path.abspath(source["path"]))
            try:
                if os.path.commonpath((target, candidate)) == target:
                    raise playback.playback_failed()
            except ValueError:
                # Volumes diferentes não podem ser descendentes da árvore própria.
                pass
        self._last_sources = tuple(Path(str(record["path"])) for record in snapshot.validation["sources"])
        rate = live.review_frame_rate(snapshot.document, snapshot.validation)
        frame = live.review_frame_index(start, snapshot.duration_s, rate)
        width, height = live.live_canvas(snapshot.validation, resolution)
        audio = live.prepare_review_audio(self.root, snapshot.document, snapshot.validation, start)
        token = secrets.token_urlsafe(32)
        lease = Lease(token, session, snapshot, resolution, frame, self._clock(), cursor=frame, cursor_at=self._clock(),
                      plan=plan)
        with self._lock:
            self._leases[token] = lease
            self._ensure_preload_thread()
        self._preload_wake.set()
        return {"lease": token, "first_frame": frame, "rate_num": rate.numerator,
                "rate_den": rate.denominator, "duration_s": snapshot.duration_s,
                "width": width, "height": height, "audio": audio.graph.audio_label is not None}

    def get(self, session: Session, token: str, *, renew: bool = True) -> Lease:
        """Recusa vínculo ausente ou pertencente a outra sessão sem revelar sua existência.

        Todo pedido da página renova o vínculo. `renew=False` só confere que ele ainda vale: é como a pré-carga, que age em
        nome da página mas não é a página, usa o vínculo sem prolongar a vida dele (uma aba que sumiu sem avisar expira em
        `SESSION_ACTIVE_S`, e a pré-carga para junto, em vez de seguir até o fim do episódio).
        """
        with self._lock:
            lease = self._leases.get(token)
            if lease is None or lease.session is not session:
                raise CliError(code="UI_TOKEN_INVALID", message="Sessão inválida. Abra a interface de novo pela CLI.",
                               exit_code=EXIT_CODES["STATE"])
            if self._clock() - lease.last_seen > SESSION_ACTIVE_S:
                raise CliError(code="UI_TOKEN_INVALID", message="Sessão inválida. Abra a interface de novo pela CLI.",
                               exit_code=EXIT_CODES["STATE"])
            if renew:
                lease.last_seen = self._clock()
            return lease

    def start_audio(self, lease: Lease, arguments: list[str], *, abandoned: Callable[[], bool] | None = None):
        """Restringe a criação do encoder ao período em que o vínculo ainda está ativo.

        O áudio acompanha o play, então tem a prioridade do cursor: recolhe um secundário e, sem vaga, espera
        o prazo curto de `_start_when_free` em vez de falhar na hora. O pedido que o navegador já largou
        (`abandoned`) sai da espera: o áudio é substituído por tipo (`replace`), e um pedido velho que ainda
        esperasse vaga mataria o processo do pedido novo que o sucedeu.
        """
        def check() -> None:
            """Vínculo ainda ativo, na versão vigente e com o navegador presente, a cada tentativa de vaga."""
            self.get(lease.session, lease.token)
            self.require_current(lease)
            if abandoned is not None and abandoned():
                raise playback.playback_failed()

        return self._start_when_free(lease, playback.review_audio_kind(lease.token), arguments, check=check,
                                     background=lambda: False, stderr_pipe=True, replace=True)

    def audio_superseded(self, lease: Lease, child: Any) -> bool:
        """O encoder do áudio deste pedido foi substituído por um pedido mais novo do mesmo vínculo.

        `start_audio` abre o áudio com `replace=True`: o pedido novo mata o encoder do anterior e fica com o tipo
        `review-audio-<vínculo>`. O pedido velho então vê o próprio encoder morrer, o que não é falha dele nem do FFmpeg;
        quem o atende usa isto para não responder 500 (erro do servidor) a um pedido que já foi trocado (busca do cursor,
        nova tentativa da página). Falso quando o encoder ainda é o registrado, ou seja, quando ele morreu sozinho.
        """

        return not lease.session.slots.holds(playback.review_audio_kind(lease.token), child)

    def _cursor_waiting(self, session: Session) -> bool:
        """Há algo do cursor (janela ou áudio) esperando vaga nesta sessão; chamar com a trava do manager."""
        return self._cursor_waiters.get(session.identifier, 0) > 0

    def _start_when_free(self, lease: Lease, kind: str, arguments: list[str], *, check: Callable[[], None],
                         background: Callable[[], bool], stderr_pipe: bool = False, replace: bool = False,
                         rank: Callable[[], int] | None = None):
        """Inicia o FFmpeg quando houver vaga, esperando sem segurar a trava do manager (A4).

        Cada tentativa roda sob a trava: `check` levanta se ninguém mais quer o job (página que saiu,
        pedido abandonado, plano que mudou) e `background` diz se ele é preparo de fundo naquele instante
        (pode ser promovido ao cursor enquanto espera). Com `SlotsBusy` a espera acontece fora da trava, em
        `ProcessSlots.wait_change`, e a tentativa se repete a cada mudança de vaga ou a cada `SLOT_RECHECK_S`.

        - Fundo: espera sem prazo e sem erro, e não tenta enquanto algo do cursor da sessão espera
          (`_cursor_waiting`), então nunca toma a vaga que ele aguarda.
        - Cursor: tenta recolher um secundário (feito pelo `start`); sem secundário espera até
          `FOREGROUND_SLOT_WAIT_S` e então falha com o erro público de reprodução.

        - Ordem entre os de fundo (A3): quem passa `rank` (a janela: sua posição atual na fila em volta do cursor, que
          muda quando a agulha anda) só tenta a vaga se nenhum outro job de fundo da sessão com posição melhor já espera
          por ela, então a vaga que se abre vai para a janela mais perto do cursor, e não para a que esperava há mais
          tempo. Ao sair da espera o job acorda os demais.

        ponytail: a posição só decide entre jobs que já esperam a vaga: o que ainda prepara o render (só o ffprobe dele
        levou 0,12 a 0,33 s por janela no S04E41, medido no passo 4b) não segura a vaga dos outros, que ficaria ociosa
        enquanto ele prepara (escolha por raciocínio, sem medição gravada do efeito na pré-carga inteira: registrar o
        job já na eleição é a alternativa, se a ordem importar mais que o aproveitamento da vaga). E o que não passa
        `rank` (o proxy automático) continua sem ordem de chegada (o primeiro a reconferir leva a vaga) e fora da
        disputa; dar ao proxy a posição da primeira janela que o usa se a medição mostrar proxy de fonte distante na
        frente de janela próxima.
        """
        slots = lease.session.slots
        identifier = lease.session.identifier
        deadline: float | None = None
        waiting = False

        def leave_cursor_queue() -> None:
            """Tira esta espera da contagem do cursor; chamar com a trava do manager."""
            nonlocal waiting
            if waiting:
                waiting = False
                remaining = self._cursor_waiters.get(identifier, 0) - 1
                if remaining > 0:
                    self._cursor_waiters[identifier] = remaining
                else:
                    self._cursor_waiters.pop(identifier, None)

        try:
            while True:
                with self._lock:
                    check()
                    is_background = background()
                    if is_background:
                        leave_cursor_queue()
                        deadline = None
                        if rank is not None:
                            self._bg_waiting[kind] = (lease.session, rank)
                    else:
                        self._bg_waiting.pop(kind, None)
                    if is_background and (self._cursor_waiting(lease.session)
                                          or self._better_waiter(kind, lease.session, rank)):
                        version = slots.version
                    else:
                        try:
                            return slots.start(kind, arguments, stderr_pipe=stderr_pipe, replace=replace,
                                               secondary=is_background)
                        except playback.SlotsBusy as busy:
                            version = busy.version
                    if not is_background:
                        if deadline is None:
                            deadline = time.monotonic() + FOREGROUND_SLOT_WAIT_S
                        if not waiting:
                            waiting = True
                            self._cursor_waiters[identifier] = self._cursor_waiters.get(identifier, 0) + 1
                pause = SLOT_RECHECK_S
                if deadline is not None:
                    pause = min(pause, deadline - time.monotonic())
                    if pause <= 0:
                        raise playback.playback_failed()
                slots.wait_change(version, pause)
        finally:
            with self._lock:
                had_waited = waiting
                leave_cursor_queue()
                ranked = self._bg_waiting.pop(kind, None) is not None
            if had_waited or ranked:
                # Os de fundo que esperavam o cursor ou este job voltam a tentar.
                slots.notify()

    def _better_waiter(self, kind: str, session: Session, rank: Callable[[], int] | None) -> bool:
        """Outro job de fundo da sessão, com posição melhor na fila, espera a vaga; chamar com a trava do manager."""
        if rank is None:
            return False
        mine = (rank(), kind)
        return any((other_rank(), other) < mine for other, (owner, other_rank) in self._bg_waiting.items()
                   if other != kind and owner is session)

    def _watch_request(self, request: _Request, session: Session, abandoned: Callable[[], bool] | None) -> None:
        """Vigia a conexão do navegador enquanto a janela é preparada; fechada, o pedido deixa de contar."""
        if abandoned is None:
            return

        # ponytail: uma thread de vigia por pedido de janela em preparo (no máximo as poucas janelas de uma
        # sessão), trocar por uma vigia única com `select` se a pré-carga passar a manter dezenas de pedidos.
        def run() -> None:
            """Confere a conexão até o pedido terminar; ao ser abandonado, solta o interesse e sai."""
            while not request.stop.wait(CLIENT_POLL_S):
                if abandoned():
                    self._abandon(request, session)
                    return

        try:
            threading.Thread(target=run, daemon=True).start()
        except RuntimeError:
            # ponytail: sem thread para a vigia o pedido segue sem detecção de abandono (o encode termina e o
            # job é publicado como antes da phase 9); nunca pode deixar o job eleito sem dono.
            pass

    def _abandon(self, request: _Request, session: Session) -> None:
        """O navegador largou este pedido: sem outro interessado na janela, encerra o FFmpeg e devolve a vaga.

        O interesse da página só some se nenhum outro pedido vivo dela pede a mesma janela (uma busca de volta
        à mesma janela chega antes de a vigia notar o pedido anterior). A janela segue para quem ainda a quer,
        mas sem cursor entre eles vira secundária e pode ser recolhida; sem ninguém, `cancel` mata o processo e
        acorda o job que ainda esperava vaga.
        """
        with self._lock:
            if request.abandoned or request.finished:
                return
            request.abandoned = True
            users = self._job_users.get(request.key)
            if users is None:
                return
            alive = [item for item in self._requests.get(request.key, ())
                     if item.token == request.token and not (item.abandoned or item.finished)]
            if alive:
                users[request.token] = "foreground" if any(item.priority == "foreground" for item in alive) else "ahead"
            else:
                users.pop(request.token, None)
            kind = _job_kind(request.key)
            if not any(value == "foreground" for value in users.values()):
                self._foreground.discard(request.key)
                session.slots.demote(kind)
            if not users:
                session.slots.cancel(kind, abandoned=True)

    def _finish_request(self, request: _Request) -> None:
        """Encerra a vigia e tira o pedido da lista dos vivos da janela."""
        request.stop.set()
        with self._lock:
            request.finished = True
            pending = self._requests.get(request.key)
            if pending is not None:
                pending[:] = [item for item in pending if item is not request]
                if not pending:
                    del self._requests[request.key]

    def close(self, session: Session, token: str, *, expired_before: float | None = None) -> None:
        """Libera uma página e, sem vínculos restantes, cancela o preparo em andamento; o cache em disco persiste.

        A medição de sonoridade fica fora do cancelamento (erro B, phase 19): termina mesmo sem página aberta."""
        with self._lock:
            lease = self._leases.get(token)
            if lease is None:
                return
            if lease.session is not session:
                raise CliError(code="UI_TOKEN_INVALID", message="Sessão inválida. Abra a interface de novo pela CLI.",
                               exit_code=EXIT_CODES["STATE"])
            if expired_before is not None and lease.last_seen >= expired_before:
                return
            del self._leases[token]
            session.slots.cancel(playback.review_audio_kind(token))
            for key, users in self._job_users.items():
                users.pop(token, None)
                if not users and key[0] == session.identifier:
                    # Outra página da mesma versão pode adotar a janela ainda em preparo.
                    adopter = next((item for item in self._leases.values()
                                    if item.session is session
                                    and (item.snapshot.plan_sha256, item.snapshot.sources_fingerprint, item.resolution)
                                    == (key[1], key[2], key[3])), None)
                    if adopter is None:
                        session.slots.cancel(_job_kind(key), abandoned=True)
                    else:
                        users[adopter.token] = "ahead"
                if key[0] == session.identifier and not any(value == "foreground" for value in users.values()):
                    self._foreground.discard(key)
                    session.slots.demote(_job_kind(key))
            if self._leases:
                return
            jobs = list(self._jobs.items())
            for job, _ in jobs:
                if job[0] == session.identifier:
                    session.slots.cancel(_job_kind(job), abandoned=True)
            # A medição de sonoridade (`_gain_jobs`) NÃO é cancelada aqui: é a mais cara do cache (minutos por passada) e
            # a página que fecha costuma reabrir logo em seguida (recarga do plano); ela segue enquanto o plano que a pediu
            # tiver essa chave (`_gain_wanted`) e deixa as passadas prontas no `.gain` da chave (`loudness.encode_partial`).
            auto_jobs = list(self._auto_jobs.values()) + list(self._audio_jobs.values())
            for owner, kind, _ in auto_jobs:
                owner.slots.cancel(kind)
        for _, event in jobs:
            event.wait(timeout=30)
        for _, _, event in auto_jobs:
            event.wait(timeout=30)
        with self._lock:
            self._settle_if_unused()

    def cancel_ahead(self, lease: Lease, frame: int) -> None:
        """Cancela a antecipação desta página quando não foi adotada por outra requisição."""
        rate = live.review_frame_rate(lease.snapshot.document, lease.snapshot.validation)
        total = math.ceil(Fraction(str(lease.snapshot.duration_s)) * rate)
        if not 0 <= frame < total:
            raise CliError(code="ARGUMENT_INVALID", message="Quadro inválido.", exit_code=EXIT_CODES["ARGUMENT"])
        first, _ = window_frames(rate, total, window_of_frame(rate, frame))
        key = (lease.session.identifier, lease.snapshot.plan_sha256, lease.snapshot.sources_fingerprint,
               lease.resolution, first)
        with self._lock:
            self.get(lease.session, lease.token)
            users = self._job_users.get(key)
            if users and users.get(lease.token) == "ahead":
                del users[lease.token]
                if not users:
                    lease.session.slots.cancel(_job_kind(key), abandoned=True)

    def expire(self) -> None:
        """Descarta cada página que deixou de renovar, sem renovar páginas do mesmo cookie."""
        cutoff = self._clock() - SESSION_ACTIVE_S
        with self._lock:
            expired = [(lease.session, token) for token, lease in self._leases.items() if lease.last_seen < cutoff]
        for session, token in expired:
            self.close(session, token, expired_before=cutoff)

    def invalidate_stale(self) -> None:
        """Interrompe o preparo da versão antiga sem alterar a visão legada do plano e sem apagar o cache.

        "Vigente" é a de cada plano que alguma página exibe, mais a da raiz (como na 2.3.0, que só tinha ela): o preparo de
        uma versão é cancelado só quando ela deixou de ser a vigente do plano a que serve, nunca por outro plano ter mudado.
        """
        with self._lock:
            currents = {None: self._current_or_none(None)}
            for lease in self._leases.values():
                if lease.plan not in currents:
                    currents[lease.plan] = self._current_or_none(lease.plan)
            live = [item for item in currents.values() if item is not None]
            versions = {(item.plan_sha256, item.sources_fingerprint) for item in live}
            stale = [lease for lease in self._leases.values() if currents[lease.plan] is None or
                     (lease.snapshot.plan_sha256, lease.snapshot.sources_fingerprint) !=
                     (currents[lease.plan].plan_sha256, currents[lease.plan].sources_fingerprint)]
            for lease in stale:
                lease.session.slots.cancel(playback.review_audio_kind(lease.token))
            for key, users in self._job_users.items():
                if (key[1], key[2]) not in versions:
                    owner = next((lease.session for lease in self._leases.values() if lease.session.identifier == key[0]), None)
                    if owner is not None:
                        owner.slots.cancel(_job_kind(key))
            # As janelas e os proxies prontos são válidos por conteúdo e por validade da fonte, não pela versão do
            # plano: ficam no cache, e só o que ainda está sendo preparado para uma versão ou fonte antiga é cancelado.
            current_sources = {
                self._source_key(record) for item in live for record in item.validation["sources"]
                if record.get("kind") == "video"
            }
            for key, (owner, kind, _) in self._auto_jobs.items():
                if key not in current_sources:
                    owner.slots.cancel(kind)
            # O áudio é válido por chave de conteúdo: editar só o vídeo não cancela o que está sendo codificado.
            current_audios = {self._audio_key_of(item) for item in live}
            for key, (owner, kind, _) in self._audio_jobs.items():
                if key not in current_audios:
                    owner.slots.cancel(kind)
            # O ganho tem a chave do áudio e o mesmo critério: só a medição de um áudio que nenhuma versão usa é cancelada.
            for key, (owner, kind, _) in self._gain_jobs.items():
                if key not in current_audios and not self._gain_current(key):
                    owner.slots.cancel(kind)

    def shutdown(self) -> None:
        """Descarta todos os vínculos e encerra a pré-carga e a indexação das fontes; o cache em disco persiste para a próxima abertura."""
        self._preload_stop.set()
        self._preload_wake.set()
        thread = self._preload_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        live.stop_packet_index_builds()
        indexer = self._index_thread
        if indexer is not None and indexer is not threading.current_thread():
            indexer.join(timeout=5)
        with self._lock:
            self._leases.clear()
            self._settle_if_unused()

    @contextmanager
    def open_video(self, lease: Lease, path: Path):
        """Retém o arquivo durante o envio e recusa troca por link ou alias."""
        with self._lock:
            self.get(lease.session, lease.token)
            self.require_current(lease)
            item = next((value for value in self._paths.values() if value[0] == path), None)
            if item is None or not _owned_cache_file(path, item[2]):
                raise playback.playback_failed()
            expected = path.stat()
            source = path.open("rb")
            actual = os.fstat(source.fileno())
            if (actual.st_dev, actual.st_ino, actual.st_nlink) != (expected.st_dev, expected.st_ino, 1):
                source.close()
                raise playback.playback_failed()
            self._readers += 1
            self._active_paths[path] = self._active_paths.get(path, 0) + 1
            self._served_until.pop(path, None)  # agora quem protege é `_active_paths`
        try:
            yield source, actual.st_size
        finally:
            source.close()
            with self._lock:
                self._readers -= 1
                count = self._active_paths[path] - 1
                if count:
                    self._active_paths[path] = count
                else:
                    del self._active_paths[path]
                    if path in self._retired_paths:
                        self._retire_path(path)
                self._settle_if_unused()

    def discard_session(self, session: Session) -> None:
        """Remove os vínculos da sessão expulsa sem tocar as demais sessões."""
        with self._lock:
            tokens = [token for token, lease in self._leases.items() if lease.session is session]
        for token in tokens:
            try:
                self.close(session, token)
            except CliError as error:
                if error.code != "UI_TOKEN_INVALID":
                    raise

    @staticmethod
    def _source_key(record: dict) -> tuple[str, int, int]:
        """Identifica a fonte real e sua assinatura, sem usar um nome fornecido como caminho."""
        info = os.stat(record["path"])
        return str(record["path"]), info.st_size, info.st_mtime_ns

    def _proxy_for(self, record: Mapping[str, Any]) -> Path | None:
        """Proxy de integridade comprovada da fonte de vídeo: o explícito válido ou o automático próprio; `None` sem nenhum.

        Fonte única da escolha do proxy para as janelas (`_read_paths`) e para a tira do modo Fonte (`overview_read`).
        Chamar com a trava: o automático servido renova o uso e o inservível é descartado.
        """
        source = Path(record["path"])
        explicit = proxy.lookup_proxy(self.root, str(record["id"]), source)
        if explicit.state == "valid" and explicit.sha256 is not None and _valid_cached_file(explicit.path, explicit.sha256):
            return explicit.path
        key = self._source_key(dict(record))
        automatic = self._auto.get(key)
        if automatic and _owned_cache_file(automatic[0], automatic[1]):
            self._auto[key] = (automatic[0], automatic[1], self._clock())
            return automatic[0]
        if automatic:
            self._discard_unservable(self._auto, key, automatic[0])
        return None

    def _read_paths(self, lease: Lease, source_ids: set[str]) -> dict[str, Path]:
        """Reusa somente proxies cuja integridade esteja comprovada; senão usa a fonte original."""
        if lease.resolution == "full":
            return {}
        selected = {}
        for record in lease.snapshot.validation["sources"]:
            if record.get("kind") != "video" or record["id"] not in source_ids:
                continue
            path = self._proxy_for(record)
            if path is not None:
                selected[str(record["id"])] = path
        return selected

    @contextmanager
    def overview_read(self, record: Mapping[str, Any]) -> Iterator[tuple[Path | None, bool]]:
        """`(proxy, gpu)` para gerar a tira de quadros da fonte (modo Fonte): o proxy fica marcado em uso até o fim.

        A tira do original HEVC de 10 bits leva de 7 a 17 s na CPU por fonte de 2 a 4 min; do proxy de 720p, cerca de 1 s,
        e com NVDEC, 2 a 3 s (medição de 2026-11-29 no S04E52). O proxy marcado em `_active_paths` não é descartado pelo
        teto nem pela pressão enquanto o FFmpeg o lê. `gpu` diz se a GPU pode ser tentada quando não há proxy.
        """
        with self._lock:
            path = self._proxy_for(record) if record.get("kind") == "video" else None
            if path is not None:
                self._active_paths[path] = self._active_paths.get(path, 0) + 1
        try:
            yield path, path is None and self._gpu_usable()
        finally:
            if path is not None:
                with self._lock:
                    count = self._active_paths[path] - 1
                    if count:
                        self._active_paths[path] = count
                    else:
                        del self._active_paths[path]
                        if path in self._retired_paths:
                            self._retire_path(path)
                    self._settle_if_unused()

    def gpu_failed(self) -> None:
        """Uma tentativa de GPU de fora do gerenciador (a tira do modo Fonte) falhou: mesma pausa de `_gpu_failed`."""
        self._gpu_failed()

    def _retire_path(self, path: Path) -> None:
        """Descarta só derivado próprio que não está sendo lido por um render."""
        self._retired_paths.add(path)
        if self._active_paths.get(path, 0):
            return
        if os.path.lexists(path):
            if has_reparse_ancestor(path.parent) or not is_regular_path(path) or path.stat().st_nlink != 1:
                raise playback.playback_failed()
            info = path.stat()
            entry = _owned_manifest(path.parent).get(path.name)
            if entry is None or (info.st_dev, info.st_ino) != (entry["device"], entry["inode"]):
                raise playback.playback_failed()
            try:
                self._current()
            except CliError:
                if entry["sha256"] is None or sha256_file(path) != entry["sha256"]:
                    raise playback.playback_failed()
            self._unlink_created(path, info)
            self._forget_owned(path)
        self._retired_paths.discard(path)

    def _discard_unservable(self, index: dict, key: object, path: Path) -> None:
        """Tira do índice o derivado que não se serve mais e apaga o arquivo só se ainda se prova próprio.

        Corrompido ou sumido: sai do índice e do disco (`_retire_path`) e é refeito. Em quarentena (fora do manifesto,
        identidade divergente, alias físico): `_retire_path` recusa, o arquivo fica intacto no disco e o pedido
        não falha por isso, porque o derivado é simplesmente refeito em outro arquivo.
        """
        index.pop(key, None)
        try:
            if os.path.lexists(path):
                self._retire_path(path)
        except CliError:
            self._retired_paths.discard(path)

    @staticmethod
    def _forget_owned(path: Path) -> None:
        """Tira do manifesto a entrada de um derivado apagado, sem nunca tocar numa cessão de fonte.

        Melhor esforço: se a escrita falhar (disco cheio justamente na hora do descarte) a entrada velha fica, e é
        inofensiva, porque o arquivo não existe mais e a próxima adoção a esquece.
        """
        try:
            with _manifest_lock(path.parent.parent.parent):
                data = _owned_manifest(path.parent)
                entry = data.get(path.name)
                if entry is not None and not entry.get("protected"):
                    del data[path.name]
                    _write_owned_manifest(path.parent, data)
        except (CliError, OSError):
            pass

    def _schedule_proxy(self, lease: Lease, source_ids: tuple[str, ...], *, limit: int | None = None) -> None:
        """Começa o proxy automático das fontes necessárias que ainda não o têm, na ordem de `source_ids`, até `limit`.

        A ordem é a de quem chama: a pré-carga passa as fontes na ordem de uso a partir do cursor (decisão 2), e a janela
        publicada sem pré-carga passa as que ela leu. O padrão de `limit` é um por vez na CPU (o encode já ocupa os
        núcleos) e até `AUTO_PROXY_PARALLEL_GPU` com a GPU (NVDEC e NVENC deixam a CPU livre); a pré-carga o reduz ao que
        sobra das vagas de fundo. O limite conta jobs vivos, inclusive os que ainda esperam vaga; as vagas de FFmpeg
        seguem sendo as três da sessão, e o proxy é sempre fundo (`_start_when_free`): nunca toma a vaga do cursor e é
        recolhido por ele.
        """
        if lease.resolution == "full":
            return
        if limit is None:
            limit = AUTO_PROXY_PARALLEL_GPU if self._gpu_usable() else AUTO_PROXY_PARALLEL_CPU
        records = {str(record["id"]): record for record in lease.snapshot.validation["sources"]}
        with self._lock:
            if not self._has_users(lease):
                return
            for source_id in source_ids:
                if len(self._auto_jobs) >= limit:
                    return
                record = records.get(source_id)
                if record is None or not proxy.is_review_eligible(record):
                    continue
                source = Path(record["path"])
                explicit = proxy.lookup_proxy(self.root, str(record["id"]), source)
                if explicit.state == "valid" and explicit.sha256 and _valid_cached_file(explicit.path, explicit.sha256):
                    continue
                key = self._source_key(record)
                if key in self._auto_jobs or (key in self._auto and _owned_cache_file(self._auto[key][0],
                                                                                      self._auto[key][1])):
                    continue
                kind = "review-proxy-" + hashlib.sha256(repr(key).encode("utf-8")).hexdigest()
                event = threading.Event()
                self._auto_jobs[key] = (lease.session, kind, event)
                threading.Thread(target=self._build_proxy, args=(lease, record, key, kind, event), daemon=True).start()

    def _build_proxy(self, lease: Lease, record: dict, key: tuple[str, int, int],
                     kind: str, event: threading.Event) -> None:
        """Codifica e verifica em área própria; cancelamento nunca publica arquivo parcial.

        Com a GPU usável a primeira tentativa é NVDEC, `scale_cuda` e NVENC (`proxy._ffmpeg_arguments(gpu=True)`); FFmpeg
        que falha por conta própria ou saída reprovada na verificação (pacotes, `start_time`, duração, codec, formato
        de pixel) põe a GPU em pausa e refaz a fonte em `libx264`, com os argumentos de sempre. Sem GPU, a CPU vai direto
        e sem erro. O proxy só é publicado depois de passar na mesma verificação em qualquer das duas.

        Fonte com alfa (MEDIA-02, 2.24.0) vira ProRes 4444 com alfa, só pela CPU (`proxy._ffmpeg_arguments(alpha=True)`).
        """
        temporary = None
        temporary_identity = None
        alpha = bool(record.get("video_alpha"))
        try:
            modes = ["gpu", "cpu"] if self._gpu_usable() and not alpha else ["cpu"]
            with self._lock:
                if not self._has_users(lease):
                    return
                self.require_current(lease)
                directory = _cache_directory(self.root)
                temporary = directory / (secrets.token_hex(16) + ".part")
                with self._storage_retry(lambda: temporary.open("xb")):
                    pass
                temporary_identity = temporary.stat()
                self._storage_retry(lambda: _record_owned(temporary, None))

            def check() -> None:
                """Ainda há página usando esta fonte, na versão vigente, antes de cada tentativa de vaga."""
                if not self._has_users(lease):
                    raise playback.playback_failed()
                self.require_current(lease)

            source = Path(record["path"])
            duration = float(record["duration_seconds"])
            while True:
                # Sem vaga o proxy espera na fila, sem erro; fundo puro, nunca toma a vaga do cursor.
                child = self._start_when_free(lease, kind,
                                              proxy._ffmpeg_arguments(source, temporary, gpu=modes[0] == "gpu",
                                                                      alpha=alpha),
                                              check=check, background=lambda: True, stderr_pipe=True)
                errors = bytearray()
                def drain_errors() -> None:
                    """Drena stderr sempre, retendo só o necessário para identificar falta de espaço."""
                    assert child.stderr is not None
                    with child.stderr:
                        while chunk := child.stderr.read(4096):
                            errors.extend(chunk)
                            if len(errors) > 8192:
                                del errors[:-8192]
                reader = threading.Thread(target=drain_errors, daemon=True)
                reader.start()
                try:
                    child.wait(timeout=proxy._timeout_seconds(duration))
                    code = child.returncode
                finally:
                    playback.finalize_process(child)
                    lease.session.slots.release(kind, child)
                    reader.join(timeout=5)
                if code == 0:
                    try:
                        proxy._verify_proxy(proxy._probe_video_stream(source, duration),
                                            proxy._probe_video_stream(temporary, duration), alpha=alpha)
                    except proxy._ProxyFailure:
                        if modes[0] == "gpu":
                            # Saída da GPU reprovada: a fonte é refeita na CPU, que tem a verificação de sempre.
                            self._gpu_failed()
                            modes.pop(0)
                            continue
                        raise
                    break
                if lease.session.slots.was_preempted(child):
                    # O cursor tomou a vaga: o proxy volta à fila e recomeça quando houver outra.
                    # ponytail: recomeça do início do arquivo, aceitável enquanto a preempção for rara (a pré-carga
                    # deixa uma vaga sempre livre para o cursor, `PRELOAD_BACKGROUND_SLOTS`); retomar por trechos
                    # se a medição mostrar proxies longos recolhidos com frequência.
                    continue
                if b"no space left on device" in bytes(errors).lower():
                    with self._lock:
                        if not self._evict_inactive():
                            self._storage_error = CliError(code="PLAYBACK_FAILED",
                                message="Não há espaço suficiente para preparar a revisão.", exit_code=EXIT_CODES["OPERATION"])
                            return
                    continue
                if modes[0] == "gpu":
                    with self._lock:
                        still_wanted = self._has_users(lease)
                    if still_wanted:
                        self._gpu_failed()
                        modes.pop(0)
                        continue
                return
            digest = sha256_file(temporary)
            with self._lock:
                if not self._has_users(lease) or self._source_key(record) != key:
                    return
                self.require_current(lease)
                if (_cache_directory(self.root) != temporary.parent or not is_regular_path(temporary)
                    or temporary.stat().st_nlink != 1):
                    return
                assert temporary_identity is not None
                destination = self._publish_owned(temporary, digest, temporary_identity, {
                    "kind": "proxy", "key": _proxy_entry_key(key),
                    "source": {"path": key[0], "size": key[1], "mtime_ns": key[2]}})
                self._auto[key] = (destination, digest, self._clock())
                self._enforce_ceiling(destination)
        except CliError as error:
            if "espaço" in error.message:
                with self._lock:
                    self._storage_error = error
        except (OSError, proxy._ProxyFailure, subprocess.TimeoutExpired):
            pass  # O proxy é opcional: o cursor continua lendo o original.
        finally:
            try:
                if temporary is not None and temporary_identity is not None:
                    self._unlink_created(temporary, temporary_identity)
            except CliError as error:
                with self._lock:
                    self._storage_error = error
            with self._lock:
                self._auto_jobs.pop(key, None)
                event.set()
                self._settle_if_unused()

    # --- Áudio contínuo do episódio (phase 9, passo 8b) ---

    def _audio_key_of(self, snapshot: PlanSnapshot) -> str | None:
        """Chave de conteúdo do áudio contínuo da versão (`live.review_audio_key`), ou `None` sem áudio audível ou sem fonte.

        Memoizada por versão (plano e fontes): só depende do plano e das fontes de áudio, não de resolução nem de cursor. Uma
        falha ao calcular (fonte que sumiu do disco) não é memorizada, porque a fonte pode voltar.
        """
        memo = (snapshot.plan_sha256, snapshot.sources_fingerprint)
        with self._lock:
            if memo in self._audio_keys:
                return self._audio_keys[memo]
        try:
            key = live.review_audio_key(self.root, snapshot.document, snapshot.validation)
        except (CliError, OSError, ValueError, KeyError):
            return None
        with self._lock:
            self._audio_keys[memo] = key
            while len(self._audio_keys) > 4:
                del self._audio_keys[next(iter(self._audio_keys))]
        return key

    def _gain_needed_key(self, snapshot: PlanSnapshot) -> str | None:
        """Chave do ganho de normalização que a versão precisa, ou `None` se o plano não normaliza ou não tem áudio audível.

        É a chave do áudio contínuo (`_audio_key_of`): o ganho é função dela, e o áudio persistido a leva.
        """
        if not bool(snapshot.validation["audio_processing"].get("normalize_loudness", False)):
            return None
        return self._audio_key_of(snapshot)

    def _gain_lookup(self, key: str) -> loudness.LoudnessGain | None:
        """Ganho medido da chave, ou `None` se ainda não há um válido (a medição está por fazer ou em curso).

        Índice em memória primeiro, reconferindo só a identidade do arquivo (`stat`); se mudou, ou se o índice não o tem
        (a CLI gravou depois da adoção), lê o disco com a prova de propriedade (`gain_cache_load`) e valida o conteúdo
        (`loudness.decode_gain`: finito, de -30 a +30 dB). Valor adulterado, de outra versão ou que não se prova próprio é
        `None`, nunca um filtro; falha de leitura do cache também é `None`.
        """
        with self._lock:
            entry = self._gains.get(key)
        if entry is not None:
            try:
                info = entry.path.stat()
                if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) == entry.verified:
                    entry.used = self._clock()
                    return entry.gain
            except OSError:
                pass
            with self._lock:
                if self._gains.get(key) is entry:
                    del self._gains[key]
        try:
            payload = gain_cache_load(self.root, key)
            gain = None if payload is None else loudness.decode_gain(payload)
            if gain is None:
                return None
            path = self.root / ".tmp" / CACHE_DIRECTORY / _gain_name(key)
            info = path.stat()
        except (CliError, OSError):
            return None
        with self._lock:
            self._gains[key] = _GainEntry(path, gain, self._clock(), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        return gain

    def audio_gain(self, snapshot: PlanSnapshot, *, provisional: bool = True) -> tuple[bool, float | None]:
        """`(pronto, ganho em dB)` do áudio da versão: o que o servidor aplica ao grafo de áudio que serve.

        `(True, None)` quando o plano não normaliza (ou não tem áudio audível): nada a aplicar, o grafo é o de sempre. Com
        normalização, `(True, ganho)` quando o ganho da full já foi medido; antes disso, com `provisional`, `(True,
        estimativa)` desde que a medição em curso tenha a estimativa no PCM (UI-04, 2.23.0: o áudio ao vivo toca com ela
        enquanto o AAC confirma), e `(False, None)` antes dela, quando o servidor serve o áudio mudo e a página o pede de
        novo, sem recarregar. `provisional=False` é o do áudio persistido (`_build_audio`), que fica sob a chave do áudio
        e por isso só pode levar o ganho final.
        """
        key = self._gain_needed_key(snapshot)
        if key is None:
            return True, None
        gain = self._gain_lookup(key)
        if gain is not None:
            return True, gain.gain_db
        if provisional:
            with self._lock:
                estimate = self._gain_provisional.get(key)
            if estimate is not None:
                return True, estimate
        return False, None

    def gain_pending(self, snapshot: PlanSnapshot) -> bool:
        """O plano normaliza, tem áudio audível e o ganho dele ainda não foi medido (o áudio está mudo)."""
        key = self._gain_needed_key(snapshot)
        return key is not None and self._gain_lookup(key) is None

    def _gain_current(self, key: str) -> bool:
        """A vigente do plano que pediu a medição em curso desta chave ainda tem essa chave de áudio; chamar com a trava.

        É o que mantém a medição viva depois de a última página fechar (`close`): sem vínculo nada é "exibido", mas o plano
        não mudou e a próxima abertura precisa do ganho. Plano que mudou, ficou inválido ou saiu do trabalho encerra a
        medição como antes.
        """
        if key not in self._gain_plans:
            return False
        current = self._current_or_none(self._gain_plans[key])
        return current is not None and self._audio_key_of(current) == key

    def _gain_wanted(self, key: str) -> bool:
        """Alguma versão exibida usa o áudio (e portanto o ganho) desta chave, ou o plano da medição em curso ainda a tem.

        Chamar com a trava.
        """
        return key in self._displayed()[2] or self._gain_current(key)

    def _schedule_gain(self, lease: Lease, key: str) -> None:
        """Abre o job que mede o ganho de normalização da chave, um por chave; chamar com a trava do manager.

        É a primeira tarefa da pré-carga (A29) e, ao contrário do proxy e do áudio, NÃO é secundário: o cursor não o recolhe.
        Recolhido, ele refaria desde o início uma passada de até minutos a cada busca, e o vídeo e o scrub ficariam sempre
        na frente dele; sendo da sessão e com uma vaga só, sobram duas vagas ao cursor e a pré-carga.
        """
        if key in self._gain_jobs:
            return
        kind = "review-gain-" + key
        event = threading.Event()
        self._gain_jobs[key] = (lease.session, kind, event)
        self._gain_plans[key] = lease.plan
        try:
            threading.Thread(target=self._build_gain, args=(lease, key, kind, event), daemon=True).start()
        except RuntimeError:
            del self._gain_jobs[key]
            self._gain_plans.pop(key, None)
            event.set()

    def _build_gain(self, lease: Lease, key: str, kind: str, event: threading.Event) -> None:
        """Mede o ganho estático da versão em malha fechada (`loudness.measure_gain`) e o publica no cache.

        Cada passada do FFmpeg da medição roda numa vaga da sessão (`_start_when_free`, tipo `review-gain-<chave>`), lendo
        o `stderr` até o fim, então respeita o limite de processos, é cancelada pelo encerramento da sessão e pelo `ui stop`
        e conta em `_background_jobs`. Passada recolhida pelo cursor (não acontece com a vaga de não secundário, mas a
        vaga pode ser tomada por substituição) é refeita. Falha ou cancelamento não publica nada; falta de espaço sem nada
        descartável fica como erro seguro do cache (`_storage_error`, A26): a revisão não serve sem o ganho.
        """
        try:
            with self._lock:
                if not self._gain_wanted(key):
                    return
                snapshot = lease.snapshot
            _ensure_directory(self.root / ".tmp")
            layout = PreviewLayout(root=self.root, temporary=self.root / ".tmp", destination=self.root / "preview.mp4")

            def check() -> None:
                """Alguma versão exibida ainda usa este ganho, antes de cada tentativa de vaga (sob a trava do manager)."""
                if not self._gain_wanted(key):
                    raise playback.playback_failed()

            runs = [0]
            # Passadas depois do mix, contadas por fase (UI-04): antes da estimativa e depois dela, na confirmação do AAC.
            phase = {"estimated": False, "passes": 0}

            def advance(value: float) -> None:
                """Andamento da medição (S4), que só cresce: a página mostra o percentual na barra de estado."""
                with self._lock:
                    self._gain_progress[key] = max(self._gain_progress.get(key, 0.0), min(0.99, value))

            def run(arguments: list[str], duration_seconds: float) -> str:
                """Uma passada do FFmpeg da medição numa vaga da sessão; devolve o `stderr` (o relatório do `ebur128`).

                A primeira passada é sempre a que grava o mix (`loudness.measure_gain` lê as fontes antes de qualquer
                medição) e é a demorada: só nela o FFmpeg recebe `-progress pipe:2`, que não muda o áudio, e o `out_time_us`
                dela vale 0 a `GAIN_PROGRESS_MIX` do andamento (S4). As passadas da estimativa aproximam o andamento de
                `GAIN_PROGRESS_ESTIMATE` sem chegar a ele, a estimativa pronta o leva até lá (o áudio entra, UI-04) e as
                passadas do AAC aproximam o resto de 99%; o fim vem quando o ganho é publicado. Assim o percentual alto só
                aparece com o áudio já tocando. O relatório das passadas medidas não recebe linha de progresso.
                """
                timeout = max(60.0, min(14_400.0, duration_seconds * 8 + 30))
                first = runs[0] == 0
                runs[0] += 1
                command = ["-progress", "pipe:2", *arguments] if first else arguments
                while True:
                    child = self._start_when_free(lease, kind, command, check=check, background=lambda: False,
                                                  stderr_pipe=True)
                    timer = threading.Timer(timeout, playback.kill_process, args=(child,))
                    timer.daemon = True
                    timer.start()
                    try:
                        assert child.stderr is not None
                        with child.stderr:
                            if first:
                                lines = []
                                for line in child.stderr:
                                    if line.startswith(b"out_time_us=") and duration_seconds > 0:
                                        try:
                                            advance(GAIN_PROGRESS_MIX * min(1.0, int(line[12:].strip()) / 1e6 / duration_seconds))
                                        except ValueError:
                                            pass
                                    else:
                                        lines.append(line)
                                report = b"".join(lines)
                            else:
                                report = child.stderr.read()
                        child.wait(timeout=60)
                        code = child.returncode
                    finally:
                        timer.cancel()
                        playback.finalize_process(child)
                        lease.session.slots.release(kind, child)
                    if code == 0:
                        if first:
                            advance(GAIN_PROGRESS_MIX)
                        else:
                            phase["passes"] += 1
                            low, high = ((GAIN_PROGRESS_ESTIMATE, 0.99) if phase["estimated"]
                                         else (GAIN_PROGRESS_MIX, GAIN_PROGRESS_ESTIMATE - 0.01))
                            advance(low + (high - low) * (1 - 0.5 ** phase["passes"]))
                        return report.decode("utf-8", errors="replace")
                    if lease.session.slots.was_preempted(child):
                        continue
                    raise playback.playback_failed()

            # Passadas de uma medição interrompida (sessão descartada, plano regravado e desfeito, servidor reiniciado): ficam
            # no `.gain` da chave como registro parcial, que `decode_gain` recusa como ganho. A malha refaz só o que falta.
            try:
                saved = gain_cache_load(self.root, key)
            except (CliError, OSError):
                saved = None
            resume = None if saved is None else loudness.decode_partial(saved)

            def remember(samples: list[loudness.Measurement]) -> None:
                """Grava as passadas prontas no `.gain` da chave; melhor esforço, falha de gravação só perde o retorno."""
                try:
                    with self._lock:
                        if self._gain_wanted(key):
                            gain_cache_store(self.root, key, loudness.encode_partial(samples), guard=self._guard_unlink)
                except (CliError, OSError):
                    pass

            def estimated(gain_db: float) -> None:
                """Publica a estimativa como ganho provisório da chave (UI-04): o áudio ao vivo sai com ela até o final."""
                with self._lock:
                    if self._gain_wanted(key):
                        self._gain_provisional[key] = gain_db
                phase["estimated"], phase["passes"] = True, 0
                advance(GAIN_PROGRESS_ESTIMATE)

            try:
                gain = loudness.measure_gain(snapshot.document, snapshot.validation, layout, run, resume=resume,
                                             on_measure=remember, on_estimate=estimated)
            finally:
                with self._lock:
                    self._gain_progress.pop(key, None)
            if gain is None:
                return
            payload = loudness.encode_gain(gain)
            with self._lock:
                if not self._gain_wanted(key):
                    return
                path = gain_cache_store(self.root, key, payload, retry=self._storage_retry, guard=self._guard_unlink)
                info = path.stat()
                self._gains[key] = _GainEntry(path, gain, self._clock(),
                                              (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
                self._gain_retry_at.pop(key, None)
                self._enforce_ceiling(path)
            self._preload_wake.set()
        except CliError as error:
            with self._lock:
                # A medição falhou: o áudio volta a sair mudo antes de o erro ficar visível (nunca sem o ganho que a full terá).
                self._gain_provisional.pop(key, None)
                if "espaço" in error.message:
                    self._storage_error = error
                elif self._gain_wanted(key):
                    self._gain_retry_at[key] = self._clock() + PRELOAD_RETRY_S
        except (OSError, ValueError, subprocess.TimeoutExpired):
            with self._lock:
                self._gain_provisional.pop(key, None)
                if self._gain_wanted(key):
                    self._gain_retry_at[key] = self._clock() + PRELOAD_RETRY_S
        finally:
            with self._lock:
                self._gain_jobs.pop(key, None)
                self._gain_plans.pop(key, None)
                # Depois da publicação do final (ou da falha): sem intervalo em que nenhum dos dois ganhos exista.
                self._gain_provisional.pop(key, None)
                event.set()
                self._settle_if_unused()
            self._preload_wake.set()

    def _audio_ready(self, key: str) -> bool:
        """O áudio da chave está no índice do cache e o arquivo existe (o checksum só é conferido quando é servido)."""
        entry = self._audio.get(key)
        return entry is not None and os.path.lexists(entry.path)

    def _audio_wanted(self, key: str) -> bool:
        """Alguma versão exibida (vínculo vivo ou a vigente do plano) usa o áudio desta chave; chamar com a trava."""
        return key in self._displayed()[2]

    def _schedule_audio(self, lease: Lease, key: str) -> None:
        """Abre o job de fundo que codifica o áudio do episódio inteiro, um por chave; chamar com a trava do manager.

        É um job secundário como o proxy: espera vaga sem erro, nunca toma a do cursor e é recolhido por ele (volta à fila e
        recomeça do início, porque o normalizador contínuo não admite retomar do meio: P11).
        """
        if key in self._audio_jobs:
            return
        kind = "review-audio-episode-" + key
        event = threading.Event()
        self._audio_jobs[key] = (lease.session, kind, event)
        try:
            threading.Thread(target=self._build_audio, args=(lease, key, kind, event), daemon=True).start()
        except RuntimeError:
            del self._audio_jobs[key]
            event.set()

    def _build_audio(self, lease: Lease, key: str, kind: str, event: threading.Event) -> None:
        """Codifica o áudio contínuo desde a origem, valida a estrutura e publica no cache; cancelamento não publica parcial.

        É o mesmo grafo da full (`live.prepare_review_audio` em 0), com o mesmo ganho de normalização (`audio_gain`) e limiter desde o primeiro instante,
        e um único priming: o que o navegador recebe de qualquer ponto é recorte deste arquivo. O FFmpeg escreve o fMP4 no
        stdout e o framecrc do priming no stderr (`live.review_audio_output_arguments`); o stdout vai para um `.part` próprio.
        Só se publica (`_publish_owned`, `.m4a`, kind `audio`) o que passou em `scan_audio_fragments` (estrutura e `tfdt`), em
        `audio_codec` (codec MSE da inicialização) e que não cobre mais que a montagem (com folga de 0,25 s herdada do tempo
        em que o `loudnorm` reemitia o fim do áudio; hoje a cadeia é um ganho estático e um limiter); falha ou cancelamento apaga o `.part`. Um job recolhido pelo cursor refaz a codificação do início.

        O job vale pela chave de conteúdo, não pela versão do plano: a edição só do vídeo não o cancela, e a falha de verdade
        só adia a próxima tentativa por `PRELOAD_RETRY_S`.

        ponytail: um job recolhido pelo cursor recomeça do início (o normalizador contínuo não admite retomar do meio) e perde
        o que já codificou, até ~45 s num episódio de 441 s; como o recolhido é escolhido entre os secundários vivos sem
        critério de custo, buscas seguidas durante a primeira passada podem adiar a publicação, então escolher como vítima o
        secundário iniciado por último se a medição mostrar o áudio recolhido com frequência.
        """
        temporary = None
        temporary_identity = None
        try:
            with self._lock:
                if not self._audio_wanted(key):
                    return
                snapshot = lease.snapshot
                ready, gain_db = self.audio_gain(snapshot, provisional=False)
                if not ready:
                    return  # o ganho da full ainda não foi medido: a pré-carga lança a medição antes e acorda este job depois
                render = live.prepare_review_audio(self.root, snapshot.document, snapshot.validation, 0.0, gain_db)
            if render.graph.audio_label is None:
                return

            def check() -> None:
                """Alguma versão exibida ainda usa este áudio, antes de cada tentativa de vaga (sob a trava do manager)."""
                if not self._audio_wanted(key):
                    raise playback.playback_failed()

            while True:
                with self._lock:
                    if not self._audio_wanted(key):
                        raise playback.playback_failed()
                    directory = _cache_directory(self.root)
                    temporary = directory / (secrets.token_hex(16) + ".part")
                    temporary_identity = None
                with live.filter_script(self.root, render) as script:
                    child = self._start_when_free(
                        lease, kind, live.live_arguments(render, script, live.review_audio_output_arguments(render)),
                        check=check, background=lambda: True, stderr_pipe=True)
                    priming: list[live.ReviewPriming] = []
                    observed = threading.Event()

                    def drain() -> None:
                        """Uma única leitora extrai o priming do framecrc e drena o stderr até o encoder terminar."""
                        try:
                            assert child.stderr is not None
                            with child.stderr:
                                priming.append(live.read_review_priming(child.stderr))
                                observed.set()
                                while child.stderr.read(65536):
                                    pass
                        except (OSError, ValueError):
                            observed.set()
                            playback.kill_process(child)

                    reader = threading.Thread(target=drain, daemon=True)
                    reader.start()
                    try:
                        if _cache_directory(self.root) != temporary.parent:
                            raise playback.playback_failed()
                        assert child.stdout is not None
                        with self._storage_retry(lambda: temporary.open("xb", buffering=0)) as output:
                            temporary_identity = os.fstat(output.fileno())
                            with self._lock:
                                self._storage_retry(lambda: _record_owned(temporary, None))
                            while chunk := child.stdout.read(65536):
                                self._write_all(output, chunk)
                        child.wait(timeout=60)
                        code = child.returncode
                    finally:
                        playback.finalize_process(child)
                        lease.session.slots.release(kind, child)
                        reader.join(timeout=5)
                if code == 0 and observed.wait(5) and priming:
                    break
                if lease.session.slots.was_preempted(child):
                    # O cursor tomou a vaga: o parcial sai e o áudio volta à fila (recomeça do início do episódio).
                    self._discard_attempt(temporary, temporary_identity)
                    temporary = temporary_identity = None
                    continue
                raise playback.playback_failed()
            index = scan_audio_fragments(temporary)
            with temporary.open("rb") as handle:
                codec = audio_codec(handle.read(index.init_end))
            samples = priming[0].samples
            if (index.ticks[-1] + AUDIO_FRAME_SAMPLES - samples) > (render.duration_s + 0.25) * live.LIVE_AUDIO_SAMPLE_RATE:
                raise playback.playback_failed()
            digest = sha256_file(temporary)
            with self._lock:
                if not self._audio_wanted(key):
                    return
                if (_cache_directory(self.root) != temporary.parent or not is_regular_path(temporary)
                        or temporary.stat().st_nlink != 1):
                    return
                assert temporary_identity is not None
                destination = self._publish_owned(temporary, digest, temporary_identity, {
                    "kind": "audio", "key": key, "codec": codec, "priming": samples})
                info = destination.stat()
                self._audio[key] = _AudioEntry(destination, codec, digest, samples, self._clock(), index,
                                               (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
                self._audio_retry_at.pop(key, None)
                self._enforce_ceiling(destination)
            self._preload_wake.set()
        except CliError as error:
            with self._lock:
                if "espaço" in error.message:
                    self._storage_error = error
                elif self._audio_wanted(key):
                    self._audio_retry_at[key] = self._clock() + PRELOAD_RETRY_S
        except (OSError, ValueError, subprocess.TimeoutExpired):
            with self._lock:
                if self._audio_wanted(key):
                    self._audio_retry_at[key] = self._clock() + PRELOAD_RETRY_S
        finally:
            try:
                if temporary is not None and temporary_identity is not None:
                    self._unlink_created(temporary, temporary_identity)
            except CliError as error:
                with self._lock:
                    self._storage_error = error
            with self._lock:
                self._audio_jobs.pop(key, None)
                event.set()
                self._settle_if_unused()
            self._preload_wake.set()

    @contextmanager
    def open_audio(self, lease: Lease, frame: int):
        """Entrega o áudio persistido a partir do quadro `frame`, ou `None` quando o fluxo do cursor deve assumir.

        Devolve (dentro do `with`) `None` se a versão do vínculo não tem áudio persistido, se ele não se prova íntegro (arquivo
        sumido, SHA-256 divergente, estrutura inválida: sai do índice e do disco, só se ainda se prova próprio, e a pré-carga o
        refaz) ou se saiu do índice enquanto era conferido; uma `AudioDelivery` caso contrário, `silent` quando o cursor passa do
        último pacote. A conferência pesada (checksum e mapa de fragmentos) roda fora da trava do manager, e o arquivo, uma vez
        aberto, fica retido e protegido do descarte até o fim do envio, como `open_video`.

        ponytail: o checksum só é refeito quando tamanho, data ou numeração do arquivo mudam (`_AudioEntry.verified`), então
        um bit trocado sem mexer nesses três só é visto depois de reiniciar o servidor; reconferir a cada envio se esse modelo
        de ameaça mudar (custa ~20 ms por 10 MB, linear no episódio).
        """
        rate = live.review_frame_rate(lease.snapshot.document, lease.snapshot.validation)
        position = Fraction(frame) / rate
        with self._lock:
            self.get(lease.session, lease.token)
            self.require_current(lease)
            key = self._audio_key_of(lease.snapshot)
            entry = None if key is None else self._audio.get(key)
            if entry is not None:
                entry.used = self._clock()
        delivery = None
        source = None
        if entry is not None:
            try:
                info = entry.path.stat()
                identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                if entry.verified != identity:
                    if not _owned_cache_file(entry.path, entry.sha256):
                        raise playback.playback_failed()
                    entry.verified = identity
                if entry.index is None:
                    entry.index = scan_audio_fragments(entry.path)
            except (CliError, OSError):
                with self._lock:
                    if self._audio.get(key) is entry:
                        self._discard_unservable(self._audio, key, entry.path)
                self._preload_wake.set()
                entry = None
        if entry is not None:
            start = entry.index.start_for(position, entry.priming)
            with self._lock:
                if self._audio.get(key) is entry:
                    if start is None:
                        delivery = AudioDelivery(True, entry.codec, entry.priming)
                    else:
                        source = entry.path.open("rb")
                        actual = os.fstat(source.fileno())
                        if (actual.st_dev, actual.st_ino, actual.st_size, actual.st_mtime_ns, actual.st_nlink) != (
                                *entry.verified, 1):
                            source.close()
                            source = None
                        else:
                            self._readers += 1
                            self._active_paths[entry.path] = self._active_paths.get(entry.path, 0) + 1
                            self._served_until.pop(entry.path, None)
                            index = entry.index
                            delivery = AudioDelivery(False, entry.codec, entry.priming,
                                                     index.init_end + index.end - start, source,
                                                     ((0, index.init_end), (start, index.end)))
        try:
            yield delivery
        finally:
            if source is not None:
                source.close()
                with self._lock:
                    self._readers -= 1
                    count = self._active_paths[entry.path] - 1
                    if count:
                        self._active_paths[entry.path] = count
                    else:
                        del self._active_paths[entry.path]
                        if entry.path in self._retired_paths:
                            self._retire_path(entry.path)
                    self._settle_if_unused()

    def _gpu_usable(self) -> bool:
        """A GPU pode ser usada agora: detectada uma única vez por servidor e fora da pausa que segue a uma falha.

        A detecção (`detect_gpu`, dois FFmpeg) roda na primeira vez que alguém pergunta e o resultado fica no
        gerenciador, então nunca é repetida por janela nem por proxy. Falhou uma tentativa de GPU (`_gpu_failed`), ela
        fica fora por `GPU_COOLDOWN_S`: o retorno à CPU de cada janela e de cada proxy custaria, a cada vez, uma
        tentativa que o FFmpeg já mostrou que não completa (driver ausente, VRAM tomada por outro processo).
        """
        with self._gpu_lock:
            if self._gpu_detected is None:
                self._gpu_detected = bool(detect_gpu())
            return self._gpu_detected and self._clock() >= self._gpu_blocked_until

    def _gpu_failed(self) -> None:
        """Uma tentativa de GPU falhou por conta própria: a GPU sai de cena por `GPU_COOLDOWN_S`."""
        with self._gpu_lock:
            self._gpu_blocked_until = self._clock() + GPU_COOLDOWN_S

    def _discard_attempt(self, temporary: Path | None, identity: os.stat_result | None) -> None:
        """Apaga o parcial de uma tentativa que será refeita (falha de GPU ou preempção), só com a identidade criada."""
        if temporary is not None and identity is not None:
            with self._lock:
                self._unlink_created(temporary, identity)

    def _pump_window(self, child, output, render: live.LiveRender, sink, lease: Lease,
                     first: int, end: int, rate: Fraction) -> tuple[bool, str | None]:
        """Lê o stdout do FFmpeg da janela: grava no `.part` e, com `sink`, entrega ao navegador enquanto codifica.

        Devolve `(saída íntegra, codec do segmento de inicialização)`. Com `sink`, o primeiro envio só acontece
        quando o FFmpeg já escreveu o segmento de inicialização e o primeiro fragmento completo: o codec MSE sai do
        `avcC` da inicialização (`video_codec`) e os cabeçalhos HTTP saem junto com esses bytes, então uma falha
        anterior ainda vira uma resposta de erro comum e, se a tentativa era de GPU, o retorno à CPU é invisível.
        Falha de leitura do cabeçalho devolve `(False, None)` sem ter enviado nada. O erro de escrita no navegador
        nunca chega aqui (o `sink` o engole e se marca como quebrado): o job segue para quem mais o quer e, sem
        ninguém, o `_abandon` do vigia encerra o FFmpeg.
        """
        assert child.stdout is not None
        head_codec = None
        if sink is not None:
            try:
                initialization, head = read_video_head(child.stdout)
                head_codec = video_codec(initialization, render)
            except CliError:
                return False, None
            self._write_all(output, head)
            sink.start(first, end, rate, head_codec, head)
        while chunk := child.stdout.read(65536):
            self._write_all(output, chunk)
            if sink is not None:
                sink.write(bytes(chunk))
        return True, head_codec

    def _write_all(self, output, data) -> None:
        """Grava tudo no arquivo de preparo, repetindo depois de descartar um derivado quando falta espaço (`_storage_retry`)."""
        remaining = memoryview(data)
        while remaining:
            count = self._storage_retry(lambda: output.write(remaining))
            if not count:
                raise playback.playback_failed()
            remaining = remaining[count:]

    # --- Pré-carga do episódio (phase 9, passo 5) ---

    def note_cursor(self, lease: Lease, frame: int) -> None:
        """Registra o quadro que a página vê e acorda a pré-carga para reordenar a fila em volta dele."""
        with self._lock:
            if lease.cursor == frame:
                return
            lease.cursor, lease.cursor_at = frame, self._clock()
        self._preload_wake.set()

    def _ensure_preload_thread(self) -> None:
        """Sobe a thread da pré-carga na primeira página aberta; chamar com a trava do manager."""
        if not self._preload or self._preload_thread is not None or self._preload_stop.is_set():
            return
        thread = threading.Thread(target=self._preload_loop, name="editor-review-preload", daemon=True)
        self._preload_thread = thread
        thread.start()

    def _preload_loop(self) -> None:
        """Passadas da fila até o gerenciador encerrar: curtas com trabalho a fazer, longas com o episódio pronto.

        A pré-carga é oportunista: nenhuma falha dela chega ao navegador, e uma passada que levanta algo inesperado só é
        repetida na próxima volta, sem derrubar a thread nem a reprodução; o tipo da exceção vai ao log do servidor
        (`_log_preload_failure`).
        """
        interval = PRELOAD_TICK_S
        while not self._preload_stop.is_set():
            self._preload_wake.wait(interval)
            self._preload_wake.clear()
            if self._preload_stop.is_set():
                return
            try:
                interval = PRELOAD_TICK_S if self._preload_pass() else PRELOAD_IDLE_TICK_S
            except Exception as error:  # noqa: BLE001 - ver a docstring: a pré-carga nunca pode afetar o play
                # O log do servidor em segundo plano vai a `.tmp/ui-server.log` (`server.DiagnosticLog`), porque o stderr
                # que `ui start` descarta não serve ao diagnóstico.
                interval = PRELOAD_TICK_S
                self._log_preload_failure(type(error).__name__)

    def _log_preload_failure(self, name: str) -> None:
        """Registra a falha inesperada de uma passada da pré-carga (só o tipo da exceção), limitada por `FAILURE_LOG_REPEAT_S`."""
        self._log_failure(f"ui: falha inesperada na pré-carga ({name})")

    def _log_failure(self, line: str) -> None:
        """Registra `line` no log do servidor no máximo uma vez por `FAILURE_LOG_REPEAT_S`; nunca levanta.

        Serve a toda falha que não pode chegar a quem a provocou como erro: a da passada da pré-carga
        (`_log_preload_failure`), a do teto do cache (`_enforce_ceiling`), que roda depois de a janela já estar publicada, e a
        da janela do cursor interrompida no meio da entrega (`_render_window`, onde um JSON de erro já não cabe).
        `line` só pode ter texto fixo, a etapa, o código de saída, o motivo e o tipo da exceção (nunca caminho, token nem mensagem). O log é um favor ao
        diagnóstico: uma falha dele não pode afetar a fila nem a publicação de quem o chamou.
        """
        now = self._clock()
        last = self._failure_logged.get(line)
        if last is not None and now - last < FAILURE_LOG_REPEAT_S:
            return
        self._failure_logged[line] = now
        try:
            self._log(line)
        except Exception:  # noqa: BLE001 - ver a docstring
            pass

    def _preload_target(self) -> Lease | None:
        """Vínculo cuja versão a pré-carga atende: o de uso mais recente, vivo e na versão vigente do plano que ele exibe.

        Só os planos exibidos por algum vínculo são pré-carregados (phase 12): a raiz não é preparada enquanto as páginas
        mostram só planos de `plans/`, e a vigente de cada vínculo é a do plano dele, não a da raiz.

        ponytail: uma pré-carga por vez (a do vínculo de uso mais recente): duas abas em versões, resoluções ou planos
        diferentes disputam por recência, e a que não é a atual só recebe o que ela mesma pedir; atender várias ao mesmo
        tempo se o uso real mostrar duas abas revisando juntas.
        """
        now = self._clock()
        best: Lease | None = None
        for lease in self._leases.values():
            current = self._current_or_none(lease.plan)
            if (current is None or (lease.snapshot.plan_sha256, lease.snapshot.sources_fingerprint)
                    != (current.plan_sha256, current.sources_fingerprint) or now - lease.last_seen > SESSION_ACTIVE_S):
                continue
            if best is None or lease.last_seen > best.last_seen:
                best = lease
        return best

    def _episode_of(self, snapshot: PlanSnapshot, resolution: str) -> _Episode | None:
        """Janelas da montagem inteira de uma versão do plano numa resolução, com a chave de conteúdo de cada uma.

        Calculado uma vez por (versão, resolução) e guardado: montar o grafo de cada janela só para obter a chave custa
        ~1 ms por janela (0,12 s num episódio de 89 janelas), mas não precisa se repetir a cada passada nem a cada consulta
        de `status`. Fonte que sumiu do disco (`CliError`) deixa a versão sem pré-carga até o plano voltar a ser válido.
        """
        memo = (snapshot.plan_sha256, snapshot.sources_fingerprint, resolution)
        with self._lock:
            known = self._episodes.get(memo)
        if known is not None:
            return known
        try:
            rate = live.review_frame_rate(snapshot.document, snapshot.validation)
            total = math.ceil(Fraction(str(snapshot.duration_s)) * rate)
            silent = live._without_audio(snapshot.document)
            segments = snapshot.validation["timeline"]["segments"]
            windows = []
            for index in range(window_of_frame(rate, total - 1) + 1):
                first, end = window_frames(rate, total, index)
                needed = tuple(dict.fromkeys(source_id for source_id, _, _ in remaining_reads(
                    silent, segments, TimeWindow(float(first / rate), float(end / rate)))))
                windows.append(_EpisodeWindow(first, end, live.review_window_key(
                    self.root, snapshot.document, snapshot.validation, first, end - first, resolution), needed))
        except (CliError, OSError, ValueError, KeyError, ZeroDivisionError):
            return None
        episode = _Episode(rate, total, tuple(windows))
        with self._lock:
            self._episodes[memo] = episode
            while len(self._episodes) > 4:
                del self._episodes[next(iter(self._episodes))]
        return episode

    def _window_ready(self, window: _EpisodeWindow) -> bool:
        """A janela está no índice do cache e o arquivo existe (o checksum só é conferido quando ela é servida).

        ponytail: janela com bytes corrompidos aparece pronta na régua e é pulada pela pré-carga até ser pedida; ao servir,
        o checksum a recusa e ela é refeita. Conferir o checksum aqui custaria ler o cache inteiro a cada passada.
        """
        entry = self._paths.get(window.content)
        return entry is not None and os.path.lexists(entry[0])

    def _background_windows(self, session: Session) -> set[tuple[str, str, str, str, int]]:
        """Chaves das janelas de fundo da sessão (de pré-carga ou adiantadas pelo navegador); chamar com a trava.

        Conta o job a partir do momento em que a pré-carga o decide (`_preloading`), não só de quando ele se registra
        em `_jobs`, para duas passadas seguidas não abrirem mais jobs do que há vagas de fundo.
        """
        sid = session.identifier
        return ({key for key in self._jobs if key[0] == sid and key not in self._foreground}
                | {key for key in self._preloading if key[0] == sid})

    def _background_jobs(self, session: Session) -> int:
        """Jobs de fundo da sessão: as janelas de `_background_windows`, os proxies automáticos, o áudio contínuo e a
        medição do ganho de normalização (todos dentro do limite de FFmpeg da sessão e da fila de pré-carga)."""
        return len(self._background_windows(session)) + sum(
            1 for owner, _, _ in (*self._auto_jobs.values(), *self._audio_jobs.values(), *self._gain_jobs.values())
            if owner is session)

    def _start_preload_window(self, lease: Lease, window: _EpisodeWindow) -> None:
        """Abre o job de fundo da janela numa thread própria; chamar com a trava do manager."""
        key = (lease.session.identifier, lease.snapshot.plan_sha256, lease.snapshot.sources_fingerprint,
               lease.resolution, window.first)
        self._preloading.add(key)
        try:
            threading.Thread(target=self._preload_window, args=(lease, key, window), daemon=True).start()
        except RuntimeError:
            self._preloading.discard(key)

    def _preload_window(self, lease: Lease, key: tuple[str, str, str, str, int], window: _EpisodeWindow) -> None:
        """Prepara uma janela como adiantada (fundo) e sai; falha espera `PRELOAD_RETRY_S` antes de nova tentativa.

        É a mesma `video` do navegador, então adota o job que um pedido do cursor já abriu e é adotada por ele; um job
        que a nova ordem do cursor cancelou (`_drop_preload`) não é falha e volta a valer assim que chegar a vez dele.
        """
        try:
            self.video(lease, window.first, priority="ahead", renew=False, user=self._preload_user(lease))
        except (CliError, OSError):
            with self._lock:
                if key not in self._preload_dropped:
                    self._preload_retry_at[window.content] = self._clock() + PRELOAD_RETRY_S
        finally:
            with self._lock:
                self._preloading.discard(key)
                self._preload_dropped.discard(key)
            self._preload_wake.set()

    @staticmethod
    def _preload_user(lease: Lease) -> str:
        """Identidade da pré-carga como interessada nos jobs de uma página, distinta da identidade da própria página."""
        return "preload-" + lease.token

    def _drop_preload(self, lease: Lease, key: tuple[str, str, str, str, int]) -> None:
        """Cancela um job de pré-carga que ficou longe do cursor, sem tirá-lo de quem mais o queira; chamar com a trava."""
        self._preload_dropped.add(key)
        users = self._job_users.get(key)
        user = self._preload_user(lease)
        if users and users.get(user) == "ahead":
            del users[user]
            if not users:
                lease.session.slots.cancel(_job_kind(key), abandoned=True)

    def _proxy_candidates(self, lease: Lease, order: list[int], episode: _Episode) -> tuple[str, ...]:
        """Fontes elegíveis que ainda precisam de proxy, na ordem em que o episódio as usa a partir do cursor (decisão 2).

        Não confere checksum: uma fonte com proxy no índice ou com proxy explícito de metadados válidos já está fora da
        lista, e o checksum de quem de fato é lido é conferido ao ler (`_read_paths`), então a passada não relê
        centenas de megabytes a cada 0,5 s. Fonte que sumiu do disco sai da lista.
        """
        records = {str(record["id"]): record for record in lease.snapshot.validation["sources"]}
        ordered = dict.fromkeys(source_id for index in order for source_id in episode.windows[index].needed)
        needing = []
        for source_id in ordered:
            record = records.get(source_id)
            if record is None or not proxy.is_review_eligible(record):
                continue
            try:
                explicit = proxy.lookup_proxy(self.root, source_id, Path(record["path"]))
                key = self._source_key(record)
            except OSError:
                continue
            if explicit.state == "valid" and explicit.sha256:
                continue
            automatic = self._auto.get(key)
            if key in self._auto_jobs or (automatic is not None and os.path.lexists(automatic[0])):
                continue
            needing.append(source_id)
        return tuple(needing)

    def _schedule_packet_indexes(self, lease: Lease) -> None:
        """Indexa em segundo plano as fontes de vídeo que as janelas da versão exibida leem (`live.build_packet_index`).

        Com o índice pronto, o preparo de cada janela (`live.prepare_review_video`) acha o primeiro quadro de cada segmento
        e o quadro-chave por busca em memória, em vez de um FFprobe por segmento: 0,9 s com 4 cortes e 4,3 s com 120 por
        janela fria, medido em 2026-11-28 (`docs/estudo-velocidade-revisao.md`). Fontes: o original de cada fonte de vídeo
        e, nas frações, o proxy válido que a janela lê (`_read_paths`). Uma thread por vez, uma fonte por vez, fora da trava
        do gerenciador e das vagas de FFmpeg da sessão (o FFprobe lê pacotes sem decodificar); enquanto o índice não fica
        pronto a janela usa as sondagens de sempre, então o pedido do cursor nunca espera por ele. Só a pré-carga chama
        (o servidor); o gerenciador sem pré-carga e as chamadas diretas a `live` nunca indexam. `shutdown` encerra a
        passada em andamento (`live.stop_packet_index_builds`).

        ponytail: o índice vive na memória do processo do servidor, então cada `ui start` indexa de novo (cerca de 0,5 s por
        minuto de fonte 4K); persistir no cache da revisão, com posse e manifesto, se reabrir episódios longos pesar.
        """

        with self._lock:
            if self._index_thread is not None and self._index_thread.is_alive():
                return
            records = [record for record in lease.snapshot.validation["sources"] if record.get("kind") == "video"]
            paths = [Path(record["path"]) for record in records]
            paths.extend(self._read_paths(lease, {str(record["id"]) for record in records}).values())
            now = self._clock()
            pending = [path for path in dict.fromkeys(paths)
                       if live.ready_packet_index(path) is None and self._index_retry_at.get(str(path), 0.0) <= now]
            if not pending:
                return

            def run() -> None:
                """Indexa uma fonte por vez até acabar a lista ou o gerenciador encerrar."""
                for path in pending:
                    if self._preload_stop.is_set():
                        return
                    if not live.build_packet_index(path):
                        with self._lock:
                            self._index_retry_at[str(path)] = self._clock() + PRELOAD_RETRY_S

            self._index_thread = threading.Thread(target=run, name="editor-review-index", daemon=True)
            self._index_thread.start()

    def _preload_pass(self) -> bool:
        """Uma passada da fila: ordena o episódio em volta do cursor e abre o que cabe nas vagas de fundo.

        Devolve se ainda há o que preparar (janela pendente, em preparo ou proxy a fazer), para o laço escolher o
        intervalo da próxima. Ordem do trabalho (A3, decisão 2):
        1. a primeira vaga de fundo é de uma janela (a mais perto do cursor que falta), para o episódio andar sempre;
        2. proxies das fontes na ordem em que a montagem as usa a partir do cursor, até o limite de proxies e as vagas;
        3. janelas pelo que sobrar. Nas frações, a janela adiantada (fora da posição do cursor) que leria uma fonte com proxy
           automático em preparo espera por ele, também na primeira vaga (2.18.0).
        Com a vaga cheia e uma janela melhor esperando, sai o job de pré-carga mais longe do cursor (a agulha foi movida):
        primeiro o que ainda espera vaga, sem custo de codificação (o preparo do render, `live.prepare_review_video`, já
        foi pago e se perde: só o ffprobe dele levou 0,12 a 0,33 s por janela no S04E41, medido no passo 4b), depois o
        que tem FFmpeg vivo e ficou longe demais; a próxima passada,
        acordada pelo fim do job, usa a vaga. Os que esperam vaga a recebem por posição na fila vigente (`_better_waiter`).
        """
        with self._lock:
            lease = self._preload_target()
        if lease is None:
            return False
        self._schedule_packet_indexes(lease)
        episode = self._episode(lease)
        if episode is None:
            return False
        gpu = lease.resolution != "full" and self._gpu_usable()
        with self._lock:
            if self._storage_error is not None or lease.token not in self._leases or self._preload_stop.is_set():
                return False
            snapshot, session, now = lease.snapshot, lease.session, self._clock()
            order = preload_order(window_of_frame(episode.rate, lease.cursor), len(episode.windows))
            pending: list[tuple[int, _EpisodeWindow]] = []
            running: dict[tuple[str, str, str, str, int], int] = {}
            waiting = False
            for position, index in enumerate(order):
                window = episode.windows[index]
                if self._window_ready(window):
                    continue
                waiting = True
                key = (session.identifier, snapshot.plan_sha256, snapshot.sources_fingerprint, lease.resolution,
                       window.first)
                if key in self._preloading:
                    running[key] = position
                elif key in self._jobs:
                    continue  # o navegador já pediu esta janela (cursor ou adiantada): ela chega por esse job
                elif position == 0 and now - lease.cursor_at < PRELOAD_CURSOR_GRACE_S:
                    continue  # o pedido do navegador para a janela do cursor está a caminho e a entrega em fragmentos
                elif self._preload_retry_at.get(window.content, 0.0) <= now:
                    pending.append((position, window))
            free = PRELOAD_BACKGROUND_SLOTS - self._background_jobs(session)
            # Phase 15 (A29, decisão 14): a medição do ganho de normalização é a PRIMEIRA tarefa lançada, antes de qualquer
            # janela ou do áudio persistido. Ela não retém o vídeo nem o scrub (não é secundária e o cursor tem duas vagas
            # além dela), e enquanto dura o áudio fica mudo até a estimativa e depois sai com ela (`audio_gain`, UI-04).
            gain_key = self._gain_needed_key(snapshot)
            gain_pending = gain_key is not None and self._gain_lookup(gain_key) is None
            if (gain_pending and free > 0 and gain_key not in self._gain_jobs
                    and self._gain_retry_at.get(gain_key, 0.0) <= now):
                self._schedule_gain(lease, gain_key)
                free -= 1
            if pending and free <= 0 and running:
                # Job que ainda espera vaga (fase ausente) sai assim que uma janela melhor espera: não perde codificação, só o
                # preparo do render (décimos de segundo). Job com
                # FFmpeg vivo só sai se ficou longe demais do novo cursor, porque jogar fora o que já foi codificado custa; e
                # o que já terminou de codificar e está sendo validado e publicado nunca sai.
                queued = [key for key in running if key not in self._phase]
                victim = None
                if queued:
                    candidate = max(queued, key=running.__getitem__)
                    if running[candidate] > pending[0][0]:
                        victim = candidate
                if victim is None:
                    encoding = [key for key in running if self._phase.get(key) == "encoding"]
                    if encoding:
                        candidate = max(encoding, key=running.__getitem__)
                        if running[candidate] - pending[0][0] > PRELOAD_BACKGROUND_SLOTS:
                            victim = candidate
                if victim is not None:
                    self._drop_preload(lease, victim)
            # Proxy antes das janelas (2.18.0): nas frações, uma janela adiantada que leria o original de uma fonte cujo proxy
            # está sendo feito espera por ele, inclusive para a primeira vaga. Ela continuaria válida depois do proxy, mas
            # decodificar o original em 4K levava cerca de 4,4 s por janela contra 0,5 s pelo proxy
            # (`docs/estudo-velocidade-revisao.md`) e ainda tomava a vaga que faria o proxy andar. A janela do cursor
            # (posição 0 da fila) e o pedido do navegador não esperam; um proxy que falhou sai de `_auto_jobs` e libera as
            # janelas para o original.
            awaiting = self._sources_awaiting_proxy(lease) if lease.resolution != "full" else frozenset()
            held = [item for item in pending if item[0] != 0 and awaiting.intersection(item[1].needed)]
            pending = [item for item in pending if item[0] == 0 or not awaiting.intersection(item[1].needed)]
            if pending and not self._background_windows(session) and free > 0:
                self._start_preload_window(lease, pending.pop(0)[1])
                free -= 1
            # Passo 8b: o áudio contínuo é a segunda vaga de fundo, logo depois da janela mais perto do cursor e antes dos proxies
            # e do resto das janelas: sem ele toda busca refaz o áudio pelo FFmpeg (~1,8 s no S04E41), e uma passada só o
            # deixa pronto para qualquer ponto. Custa ~45 s num episódio de 441 s (medido), por isso é de fundo e recolhível.
            audio_key = self._audio_key_of(snapshot)
            audio_pending = audio_key is not None and not self._audio_ready(audio_key)
            if (audio_pending and not gain_pending and free > 0 and audio_key not in self._audio_jobs
                    and self._audio_retry_at.get(audio_key, 0.0) <= now):
                self._schedule_audio(lease, audio_key)
                free -= 1
            needing: tuple[str, ...] = ()
            if lease.resolution != "full" and free > 0:
                needing = self._proxy_candidates(lease, order, episode)
                if needing:
                    before = len(self._auto_jobs)
                    limit = AUTO_PROXY_PARALLEL_GPU if gpu else AUTO_PROXY_PARALLEL_CPU
                    self._schedule_proxy(lease, needing, limit=min(limit, before + free))
                    free -= len(self._auto_jobs) - before
            # O proxy agendado nesta passada também segura as janelas adiantadas que ainda não saíram.
            awaiting = self._sources_awaiting_proxy(lease) if lease.resolution != "full" else frozenset()
            held += [item for item in pending if item[0] != 0 and awaiting.intersection(item[1].needed)]
            pending = [item for item in pending if item[0] == 0 or not awaiting.intersection(item[1].needed)]
            while pending and free > 0:
                self._start_preload_window(lease, pending.pop(0)[1])
                free -= 1
            return (waiting or bool(needing) or bool(self._auto_jobs) or audio_pending or gain_pending
                    or bool(held))

    def _sources_awaiting_proxy(self, lease: Lease) -> frozenset[str]:
        """`source_id` das fontes do vínculo com proxy automático em preparo agora (`_auto_jobs`); chamar com o lock.

        Fonte sumida do disco (o `stat` de `_source_key` falha) não entra: ela não tem proxy a esperar.
        """
        awaiting = set()
        for record in lease.snapshot.validation["sources"]:
            if record.get("kind") != "video":
                continue
            try:
                key = self._source_key(record)
            except OSError:
                continue
            if key in self._auto_jobs:
                awaiting.add(str(record["id"]))
        return frozenset(awaiting)

    def status(self, lease: Lease, frame: int) -> dict[str, object]:
        """Regiões do episódio já prontas no cache (A2) e registro do cursor da página (A3).

        `ranges` são intervalos de quadros `[primeiro, fim)` da grade do vínculo, com janelas vizinhas fundidas; o
        navegador os converte pela mesma razão que a abertura informou. `preparing` diz se ainda há trabalho para este
        vínculo (janelas que faltam com a pré-carga ligada, ou proxy em preparo), o que mantém o navegador consultando.
        `measuring` (phase 15, decisão 14) diz que o plano normaliza e o ganho da full ainda não foi medido: a página mostra
        o aviso de sonoridade. `gain_provisional` (UI-04, 2.23.0) diz que, nesse meio-tempo, o áudio ao vivo já sai com a
        estimativa no PCM; antes dela ele sai mudo (204). `audio_gain_db` é o ganho que o áudio servido leva agora (o final,
        a estimativa ou `None` sem normalização ou ainda mudo): quando a medição acaba, a página só reabre o áudio que já
        tocava se o ganho final for outro.
        O quadro é conferido contra a duração da versão, e nada aqui cria derivado: quem prepara é a pré-carga, que a
        consulta apenas reordena.
        """
        episode = self._episode(lease)
        total = 0 if episode is None else episode.total
        if isinstance(frame, bool) or not 0 <= frame < max(total, 1):
            raise CliError(code="ARGUMENT_INVALID", message="Quadro inválido.", exit_code=EXIT_CODES["ARGUMENT"])
        self.note_cursor(lease, frame)
        ranges: list[list[int]] = []
        ready = 0
        windows = () if episode is None else episode.windows
        with self._lock:
            for window in windows:
                if not self._window_ready(window):
                    continue
                ready += 1
                if ranges and ranges[-1][1] == window.first:
                    ranges[-1][1] = window.end
                else:
                    ranges.append([window.first, window.end])
            audio_key = self._audio_key_of(lease.snapshot)
            audio_pending = audio_key is not None and not self._audio_ready(audio_key)
            measuring = self.gain_pending(lease.snapshot)
            gain_key = self._gain_needed_key(lease.snapshot) if measuring else None
            progress = self._gain_progress.get(gain_key) if gain_key is not None else None
            preparing = self._preload and self._preload_thread is not None and (
                ready < len(windows) or audio_pending or measuring
                or any(owner is lease.session for owner, _, _ in self._auto_jobs.values()))
        _, gain_db = self.audio_gain(lease.snapshot)
        provisional = measuring and gain_db is not None
        # `measuring_progress` (S4, 2.22.0): andamento da medição de 0 a 1 enquanto ela roda, `None` antes da primeira passada
        # e fora da medição.
        return {"resolution": lease.resolution, "total": len(windows), "ready": ready, "ranges": ranges,
                "preparing": bool(preparing), "measuring": measuring,
                "measuring_progress": None if progress is None else round(progress, 3),
                "gain_provisional": provisional, "audio_gain_db": gain_db}

    def video(self, lease: Lease, frame: int, *, priority: str = "foreground",
              abandoned: Callable[[], bool] | None = None, sink=None,
              renew: bool = True, user: str | None = None, hold: bool = False
              ) -> tuple[Path, int, int, Fraction, bool, str]:
        """Retém janelas de cinco segundos adjacentes na grade racional da versão.

        `abandoned`, quando dado, diz se o navegador largou este pedido (o servidor passa a conferência da
        conexão): o pedido abandonado deixa de ser interessado na janela e, se for o último, o FFmpeg é
        encerrado e a vaga volta (A4). Um pedido que esperava o job de outro e o vê falhar refaz a eleição.

        `sink` (phase 9, passo 4) é a entrega progressiva da janela do cursor: o pedido que for o dono do render
        de um acerto perdido entrega a janela ao navegador enquanto o FFmpeg codifica (`sink.start` com o primeiro
        fragmento, `sink.write` com o resto) e só então valida e publica; devolver a tupla normalmente significa
        que tudo foi validado e publicado, e o chamador encerra a resposta (`sink.started` diz se houve envio).
        Falha depois do primeiro envio levanta o erro sem publicar nada, e o chamador interrompe a resposta. Acerto
        de cache, adoção do job de outro pedido e antecipação (`priority="ahead"`) nunca usam o `sink`.

        `renew=False` (a pré-carga) confere o vínculo sem renová-lo (`get`), então ela nunca mantém viva uma página que sumiu.
        `user` é a identidade do interessado no job (o padrão é o vínculo da página): a pré-carga usa a sua, então o
        cancelamento da antecipação que a página faz ao buscar (`cancel_ahead`) tira só o interesse da página e nunca
        derruba a janela que a pré-carga também quer.

        `hold=True` (o servidor) marca a janela devolvida como servida (`SERVED_WINDOW_GRACE_S`, na mesma passagem pela
        trava em que ela foi escolhida ou publicada), porque o servidor a abre logo depois por `open_video`, sem a trava no
        meio, e nesse intervalo um descarte por pressão de disco a levaria. Sem ele (pré-carga, chamadas diretas) nada é
        marcado; a janela entregue em fragmentos também não, porque ninguém a abre depois.
        """
        snapshot = lease.snapshot
        rate = live.review_frame_rate(snapshot.document, snapshot.validation)
        total = math.ceil(Fraction(str(snapshot.duration_s)) * rate)
        if isinstance(frame, bool) or not 0 <= frame < total:
            raise CliError(code="ARGUMENT_INVALID", message="Quadro inválido.", exit_code=EXIT_CODES["ARGUMENT"])
        first, end = window_frames(rate, total, window_of_frame(rate, frame))
        if priority == "foreground":
            self.note_cursor(lease, frame)
        needed = tuple(dict.fromkeys(source_id for source_id, _, _ in remaining_reads(
            live._without_audio(snapshot.document), snapshot.validation["timeline"]["segments"],
            TimeWindow(float(first / rate), float(end / rate)))))
        # `key` identifica o job em andamento (versão e sessão: o preparo é cancelado com elas); `content` identifica
        # o resultado e é a chave do cache, igual para qualquer sessão e versão do plano que mostrem os mesmos quadros.
        key = (lease.session.identifier, snapshot.plan_sha256, snapshot.sources_fingerprint, lease.resolution, first)
        content = live.review_window_key(self.root, snapshot.document, snapshot.validation, first, end - first,
                                         lease.resolution)
        interested = user or lease.token
        request: _Request | None = None
        try:
            for _ in range(_ADOPTION_ATTEMPTS):
                with self._lock:
                    self.get(lease.session, lease.token, renew=renew)
                    self.require_current(lease)
                    if self._storage_error is not None:
                        raise self._storage_error
                    existing = self._paths.get(content)
                    if existing is not None and _owned_cache_file(existing[0], existing[2]):
                        self._paths[content] = (*existing[:3], self._clock())
                        if hold:
                            self._pin_served(existing[0])
                        return existing[0], first, end, rate, True, existing[1]
                    if existing is not None:
                        # Checksum divergente, arquivo sumido ou fora do manifesto: nunca é servido e é refeito;
                        # o arquivo só é apagado se ainda se prova próprio (senão fica, em quarentena).
                        self._discard_unservable(self._paths, content, existing[0])
                    event = self._jobs.get(key)
                    owner = event is None
                    if priority == "foreground":
                        self._foreground.add(key)
                        lease.session.slots.promote(_job_kind(key))
                        if not owner:
                            # Um job de fundo ainda na fila de vaga passa a esperar como cursor já.
                            lease.session.slots.notify()
                    if owner:
                        event = threading.Event()
                        self._jobs[key] = event
                        self._job_users[key] = {}
                    self._job_users[key][interested] = priority
                    if request is None:
                        request = _Request(key, interested, priority)
                        self._requests.setdefault(key, []).append(request)
                        self._watch_request(request, lease.session, abandoned)
                assert event is not None
                if owner:
                    break
                event.wait()
                with self._lock:
                    if request.abandoned:
                        raise playback.playback_failed()
                    self.get(lease.session, lease.token, renew=renew)
                    self.require_current(lease)
                    existing = self._paths.get(content)
                    if existing is not None and _owned_cache_file(existing[0], existing[2]):
                        if hold:
                            self._pin_served(existing[0])
                        return existing[0], first, end, rate, True, existing[1]
                # O job que esperávamos falhou (cancelado, recolhido ou abandonado por quem o iniciou):
                # a eleição se repete e este pedido pode passar a ser o dono.
            else:
                raise playback.playback_failed()
            return self._render_window(lease, key, content, first, end, rate, needed, event,
                                       sink=sink if priority == "foreground" else None, pin=hold)
        finally:
            if request is not None:
                self._finish_request(request)

    def _render_window(self, lease: Lease, key: tuple[str, str, str, str, int], content: str, first: int, end: int,
                       rate: Fraction, needed: tuple[str, ...], event: threading.Event, *, sink=None, pin: bool = False
                       ) -> tuple[Path, int, int, Fraction, bool, str]:
        """Dono do job da janela: codifica em `.part`, valida e publica; só ele libera o job no fim.

        Perdendo a vaga para o cursor (recolhida), a janela descarta o parcial e volta à fila em vez de
        falhar. Qualquer outra saída diferente de zero, ou ninguém mais interessado, é falha.

        `pin` é o `hold` de `video()` (o servidor, que abre a janela logo depois): marca a janela publicada como servida
        (`SERVED_WINDOW_GRACE_S`). O padrão é falso, como o de `hold`: quem não pede não protege nada do descarte.

        Leitura e entrega (phase 9, passo 4):
        - `live.review_decode_accel` escolhe NVDEC ou CPU para as entradas originais; falha do FFmpeg da tentativa de
          GPU, por conta própria, refaz a janela na CPU (e põe a GPU em pausa), de forma invisível enquanto nada foi
          enviado ao navegador (`sink.started`). Depois do primeiro envio uma repetição duplicaria quadros no
          MSE, então a falha vira erro do pedido, a resposta é interrompida e o navegador pede de novo.
        - Com `sink` o dono entrega ao navegador enquanto o FFmpeg codifica (`_pump_window`). O arquivo só é validado
          (`_validate_video`, que também confere o codec da inicialização), somado e publicado no cache depois do fim
          do FFmpeg; nada que falhou na validação é publicado, e o pedido seguinte refaz a janela.
        - Falha depois do primeiro envio (resposta interrompida) vai ao log do servidor (`.tmp/ui-server.log`) com a etapa
          (`preparo`, `filtro`, `vaga`, `codificacao`, `validacao` ou `publicacao`), o código de saída do FFmpeg, o motivo
          (só `saida_ffmpeg`, `preempcao`, `abandono` e `validacao_publicacao`, a lista fechada da D7) e o tipo da
          exceção, uma vez por `FAILURE_LOG_REPEAT_S`. Mapeamento: só pedido ou página que se foram são `abandono`; plano
          trocado durante a janela (`require_current` levanta `PLAN_INVALID`, com o FFmpeg derrubado ou não) e qualquer
          outra falha sem causa conhecida, inclusive a escrita do arquivo de preparo em disco (`_write_all`), são
          `validacao_publicacao`.
        """
        snapshot = lease.snapshot
        temporary: Path | None = None
        temporary_identity = None
        read_paths: dict[str, Path] = {}
        # Etapa em curso, só para o log da resposta interrompida (`_log_failure`): onde a janela do cursor caiu.
        stage = "preparo"
        # Código de saída do FFmpeg da última tentativa e motivo da interrupção (`saida_ffmpeg`, `preempcao`, `abandono` ou `validacao_publicacao`), só para a
        # mesma linha de log: o motivo é gravado onde a causa é conhecida e, sem ele, vale `validacao_publicacao` (ver o `except`).
        exit_code: int | None = None
        reason: str | None = None

        def check() -> None:
            """Ainda há página nesta versão e pedido que queira a janela, antes de cada tentativa de vaga."""
            nonlocal reason
            if not self._has_users(lease) or not self._job_users.get(key):
                reason = "abandono"
                raise playback.playback_failed()
            self.require_current(lease)

        windows_total = window_of_frame(rate, math.ceil(Fraction(str(snapshot.duration_s)) * rate) - 1) + 1
        index = window_of_frame(rate, first)

        def rank() -> int:
            """Posição desta janela na fila em volta do cursor atual da página (0 é a do cursor); acompanha a agulha."""
            try:
                return preload_order(window_of_frame(rate, lease.cursor), windows_total).index(index)
            except ValueError:
                return windows_total

        def wanted() -> bool:
            """Alguém ainda quer esta janela (o FFmpeg falhou por conta própria, não foi cancelado nem abandonado)."""
            with self._lock:
                return self._has_users(lease) and bool(self._job_users.get(key))

        try:
            with self._lock:
                read_paths = self._read_paths(lease, set(needed))
                for path in read_paths.values():
                    self._active_paths[path] = self._active_paths.get(path, 0) + 1
            render = live.prepare_review_video(self.root, snapshot.document, snapshot.validation,
                                               first, end - first, lease.resolution, read_paths=read_paths)
            modes = ["gpu", "cpu"] if live.review_decode_accel(render, gpu=self._gpu_usable()) == "gpu" else ["cpu"]
            head_codec = None
            while True:
                with self._lock:
                    self._phase.pop(key, None)
                    if not self._has_users(lease):
                        reason = "abandono"
                        raise playback.playback_failed()
                    directory = _cache_directory(self.root)
                    temporary = directory / (secrets.token_hex(16) + ".part")
                    temporary_identity = None
                stage = "filtro"
                with live.filter_script(self.root, render) as script:
                    stage = "vaga"
                    child = self._start_when_free(
                        lease, _job_kind(key),
                        live.live_arguments(render, script, live.review_video_output_arguments(render),
                                            accel=modes[0]),
                        check=check, background=lambda: key not in self._foreground, rank=rank)
                    self._phase[key] = "encoding"
                    stage = "codificacao"
                    try:
                        if _cache_directory(self.root) != temporary.parent:
                            raise playback.playback_failed()
                        with self._storage_retry(lambda: temporary.open("xb", buffering=0)) as output:
                            temporary_identity = os.fstat(output.fileno())
                            with self._lock:
                                self._storage_retry(lambda: _record_owned(temporary, None))
                            intact, head_codec = self._pump_window(child, output, render, sink, lease, first, end, rate)
                        if not intact:
                            playback.kill_process(child)
                        child.wait(timeout=30)
                        code = child.returncode if intact else 1
                        exit_code = child.returncode
                        if code == 0:
                            # Antes de devolver a vaga e sob a trava: o FFmpeg já terminou, e entre soltar a vaga e marcar a
                            # fase o job seguia "encoding", então a pré-carga podia escolhê-lo como vítima (`_drop_preload`)
                            # e jogar fora uma janela inteira codificada que só falta validar e publicar.
                            with self._lock:
                                self._phase[key] = "finishing"
                    finally:
                        playback.finalize_process(child)
                        lease.session.slots.release(_job_kind(key), child)
                if code == 0:
                    break
                started = sink is not None and sink.started
                if lease.session.slots.was_preempted(child):
                    if started:
                        reason = "preempcao"
                        raise playback.playback_failed()
                    # O cursor tomou a vaga: descarta o parcial e a janela volta à fila.
                    self._discard_attempt(temporary, temporary_identity)
                    temporary = temporary_identity = None
                    continue
                # A causa vem da marca de `cancel(abandoned=True)` posta na morte do processo; `wanted()` sozinho erra quando
                # o navegador abandona e pede a mesma janela de novo antes de o dono conferir (scrub): o pedido novo já
                # a quer, mas este FFmpeg morreu por abandono e nunca pode pausar a GPU nem sair `saida_ffmpeg`.
                still_wanted = not lease.session.slots.was_abandoned(child) and wanted()
                if modes[0] == "gpu" and still_wanted:
                    self._gpu_failed()
                    if not started and len(modes) > 1:
                        modes.pop(0)
                        self._discard_attempt(temporary, temporary_identity)
                        temporary = temporary_identity = None
                        continue
                # Ninguém mais queria a janela (pedido ou página que se foi): o FFmpeg foi encerrado, não falhou.
                reason = "saida_ffmpeg" if still_wanted else "abandono"
                if still_wanted:
                    # Plano trocado durante a janela: a troca cancela a versão e o FFmpeg cai por isso, então o motivo
                    # é o da versão que deixou de ser a vigente (a D7 o encaixa em `validacao_publicacao`).
                    try:
                        self.require_current(lease)
                    except CliError:
                        reason = "validacao_publicacao"
                raise playback.playback_failed()
            stage = "validacao"
            codec = self._validate_video(temporary, render)
            if head_codec is not None and codec != head_codec:
                raise playback.playback_failed()
            stage = "publicacao"
            digest = sha256_file(temporary)
            with self._lock:
                if not self._has_users(lease) or not self._job_users.get(key):
                    reason = "abandono"
                    raise playback.playback_failed()
                self.require_current(lease)
                if (_cache_directory(self.root) != temporary.parent or not is_regular_path(temporary)
                    or temporary.stat().st_nlink != 1):
                    raise playback.playback_failed()
                assert temporary_identity is not None
                destination = self._publish_owned(temporary, digest, temporary_identity, {
                    "kind": "window", "key": content, "codec": codec, "first": first, "end": end})
                self._paths[content] = (destination, codec, digest, self._clock())
                if pin and not (sink is not None and sink.started):
                    # A janela entregue em fragmentos já foi toda ao navegador e não será aberta depois.
                    self._pin_served(destination)
                self._enforce_ceiling(destination)
            if self._preload:
                # A pré-carga decide a ordem dos proxies (fontes por uso a partir do cursor) e a concorrência.
                self._preload_wake.set()
            else:
                self._schedule_proxy(lease, needed)
            return destination, first, end, rate, False, codec
        except Exception as error:
            if sink is not None and sink.started:
                # A resposta já começou e o servidor a interrompe sem terminador: sem esta linha a falha some (o stderr do
                # servidor em segundo plano é descartado). Só etapa, código de saída, motivo e tipos, nunca a mensagem, o
                # caminho nem o token. Motivos só os quatro da D7: sem motivo gravado (plano trocado, disco, escrita do
                # preparo), `validacao_publicacao`.
                if reason is None:
                    reason = "validacao_publicacao"
                code_text = "nenhum" if exit_code is None else str(exit_code)
                self._log_failure(f"ui: janela da revisão interrompida na etapa {stage} (saida={code_text}, "
                                  f"motivo={reason}, {_exception_kind(error)})")
            raise
        finally:
            try:
                if temporary is not None and temporary_identity is not None:
                    self._unlink_created(temporary, temporary_identity)
            finally:
                with self._lock:
                    for path in read_paths.values():
                        count = self._active_paths[path] - 1
                        if count:
                            self._active_paths[path] = count
                        else:
                            del self._active_paths[path]
                            if path in self._retired_paths:
                                self._retire_path(path)
                    self._jobs.pop(key, None)
                    self._job_users.pop(key, None)
                    self._foreground.discard(key)
                    self._phase.pop(key, None)
                    event.set()
                    self._settle_if_unused()

    @staticmethod
    def _validate_video(path: Path, render: live.LiveRender) -> str:
        """Valida o vídeo e devolve o codec MSE a partir do avcC do arquivo produzido."""
        try:
            result = process.run_tool("ffprobe", ["-v", "error", "-count_frames", "-show_frames", "-select_streams", "v:0", "-show_data",
                "-show_entries", "stream=codec_name,codec_tag_string,extradata,width,height,r_frame_rate,avg_frame_rate,time_base,nb_read_frames:frame=best_effort_timestamp,duration,pkt_duration", "-of", "json", str(path)],
                timeout_seconds=30)
            payload = json.loads(result.stdout)
            streams = payload["streams"]
            info = streams[0]
            if (result.returncode != 0 or len(streams) != 1 or info["codec_name"] != "h264" or info["codec_tag_string"] != "avc1"
                or int(info["width"]) != render.width or int(info["height"]) != render.height
                or int(info["nb_read_frames"]) != render.frame_count):
                raise ValueError
            time_base = Fraction(info["time_base"])
            frames = payload["frames"]
            if time_base <= 0 or len(frames) != render.frame_count:
                raise ValueError
            if render.frame_count == 1:
                # Com um quadro o FFprobe pode estimar r_frame_rate errado; a taxa média
                # e a duração do quadro, em ticks do stream, precisam coincidir com a grade.
                frame_duration = frames[0].get("duration", frames[0].get("pkt_duration"))
                if (Fraction(info["avg_frame_rate"]) != render.frame_rate_ratio or
                    abs(int(frame_duration) * time_base - 1 / render.frame_rate_ratio) > time_base):
                    raise ValueError
            elif Fraction(info["r_frame_rate"]) != render.frame_rate_ratio:
                raise ValueError
            for index, frame in enumerate(frames):
                timestamp = int(frame["best_effort_timestamp"]) * time_base
                if abs(timestamp - Fraction(index, 1) / render.frame_rate_ratio) > time_base:
                    raise ValueError
            avcc = _codec_prefix(info, 4)
            if avcc[0] != 1:
                raise ValueError
            return "avc1." + avcc[1:].hex()
        except (process.ProcessExecutionError, ValueError, KeyError, IndexError, TypeError, ZeroDivisionError) as error:
            raise playback.playback_failed() from error
