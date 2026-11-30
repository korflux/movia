"""Constantes únicas do servidor da interface: segurança, sessões, processos, prazos e allowlists.

Fonte única lida por `instance` (CLI), `server`, `sessions`, `state`, `playback` e, na T7, por
`capabilities` (`operations.ui`). Nenhum valor daqui vem de entrada externa; os que o operador ou o
teste podem reduzir (prazo de inatividade, janela de sessão ativa) entram por parâmetro interno com
estes valores como padrão.
"""

from __future__ import annotations

import re


# --- Endereço, identidade e registro da instância ---
HOST = "127.0.0.1"
"""O servidor só escuta em loopback; escutar fora disso exige decisão do humano (spec, Ask first)."""

REGISTRY_NAME = "ui-instance.json"
"""Registro da instância em `.tmp` do trabalho: pid, porta, token e identidade; removido no encerramento."""

LIVE_FILTER_PREFIX = ".live-filter-"
"""Prefixo dos scripts de filtro do render ao vivo em `.tmp` (`render.preview._create_filter_script(..., "live")`).

Cada stream e cada quadro grava o seu e o apaga ao terminar; o `ui stop` apaga os que o encerramento à força deixou.
"""

INSTANCE_HEADER = "X-Editor-Instance"
"""Cabeçalho de toda resposta com a identidade (aleatória, não é o token) da instância.

Permite ao `ui start` e ao `ui stop` provar que a porta registrada (no registro ou, sem ele, no mapeamento da posse do
servidor) é a nossa antes de reaproveitar ou encerrar um processo, sem autenticação e sem revelar dado do trabalho.
"""

PID_HEADER = "X-Editor-Pid"
"""Cabeçalho de toda resposta com o pid do processo que atende a porta.

O `ui stop` e o `ui start` só encerram o pid que o próprio servidor da porta informa e que o registro (ou o
mapeamento da posse) repete: um registro ou mapeamento forjado com o pid de outro programa e a porta de um servidor
real não passa pela sondagem.
"""

START_TIMEOUT_S = 30.0
"""Prazo para o servidor registrar a instância e responder; passado isso o `start` falha com `UI_START_FAILED`."""

STOP_TIMEOUT_S = 10.0
"""Prazo para o servidor deixar de responder depois do encerramento forçado."""

PROBE_TIMEOUT_S = 2.0
"""Prazo da sondagem de identidade da instância registrada."""

# --- Sessão ---
TOKEN_BYTES = 32
"""Entropia do token da URL e do identificador de sessão (suposição 13 e A2)."""

TOKEN_MAX_CHARS = 128
"""Teto do `token` aceito na query de entrada (o token real tem 43 caracteres)."""

TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
"""Alfabeto de `secrets.token_urlsafe`."""

COOKIE_PREFIX = "editor_ui_session_"
"""Prefixo do cookie de sessão; a porta é acrescentada (cookies não são isolados por porta)."""

SESSION_LIMIT = 2
"""Sessões de navegador simultâneas por instância."""

SESSION_ACTIVE_S = 120.0
"""Uma sessão é simultânea se fez algum pedido autenticado nesta janela; a ociosa mais antiga é descartada."""

IDLE_TIMEOUT_S = 2 * 60 * 60
"""Sem pedido autenticado por este prazo o servidor encerra sozinho (suposição 9)."""

# --- Processos ---
PROCESS_KINDS = ("stream", "source", "frame")
"""Tipos de FFmpeg legados da sessão: stream da montagem, stream da fonte inteira (modo Fonte) e extração de quadro.

Há um de cada tipo por plano exibido (`playback.slot_kind`: `stream` na raiz, `stream:<plano>` num plano de `plans/`), então
duas páginas do mesmo navegador em planos diferentes tocam juntas sem se derrubar; o quadro de scrub da montagem e o da fonte
dividem o tipo `frame`, pois a tela só mostra um modo por vez.
"""

MAX_PROCESSES_PER_SESSION = len(PROCESS_KINDS)
"""No máximo três FFmpeg por sessão, somando todas as páginas dela; um pedido novo do mesmo tipo e plano encerra o anterior.

Política de disputa entre páginas (phase 12, SEC-01): a vaga por página nunca fura este teto. Pedido legado (stream, fonte,
quadro) sem vaga livre e sem processo de fundo a recolher é recusado com `PLAYBACK_FAILED`, sem encerrar o FFmpeg de outra página;
a revisão (janela, áudio) espera pela vaga ou recolhe o fundo, como na phase 9.
"""

# --- Pré-carga do episódio (phase 9, passo 5) ---
PRELOAD_ENV = "EDITOR_UI_PRELOAD"
"""Variável de ambiente interna: o valor `0` desliga a pré-carga do episódio no servidor; qualquer outro, ou a ausência, a liga.

Não é opção de `ui start`: existe para a medição isolada (bench) e para os testes de outros comportamentos, que conferem
exatamente o que o pedido deles prepara e não podem ver janelas que ninguém pediu. O servidor herda o ambiente de quem o inicia.
"""

PRELOAD_AHEAD_WINDOWS = 6
"""Janelas logo depois da do cursor que a pré-carga atende antes de qualquer janela anterior (30 s com a janela de 5 s).

Ordem da fila: a janela do cursor, estas "seguintes", as "anteriores próximas" (`PRELOAD_BEHIND_WINDOWS`) e o resto do
episódio, primeiro o que vem depois do cursor e então o que vem antes, do mais próximo ao mais distante.
"""

PRELOAD_BEHIND_WINDOWS = 2
"""Janelas imediatamente antes da do cursor que entram na fila logo depois das seguintes (voltar poucos segundos é comum)."""

PRELOAD_BACKGROUND_SLOTS = MAX_PROCESSES_PER_SESSION - 1
"""Vagas de FFmpeg que o preparo de fundo (janelas, áudio contínuo do episódio e proxies automáticos) ocupa ao mesmo tempo numa sessão.

Uma vaga fica sempre para o cursor: o cursor ainda pode recolher um processo de fundo (`ProcessSlots.start`), mas assim
quase nunca precisa, e o proxy de vários segundos (ou os ~45 s do áudio contínuo de um episódio) não é jogado fora a cada busca.
"""

PRELOAD_TICK_S = 0.5
"""Intervalo máximo entre duas passadas da fila de pré-carga; mudança de cursor, fim de job e abertura a acordam antes."""

PRELOAD_CURSOR_GRACE_S = 2.0
"""Quanto a pré-carga deixa a janela do cursor para o pedido do navegador depois que o cursor muda (abertura ou busca).

O navegador pede a janela do cursor logo que abre ou busca, e só esse pedido a entrega em fragmentos enquanto o FFmpeg
codifica (primeiro quadro em ~1 s); se a pré-carga a pegasse antes, o pedido apenas esperaria o job acabar e receberia a
janela inteira. Passado o prazo sem pedido (aba pausada sobre uma região que não está pronta) a pré-carga a prepara.
"""

PRELOAD_IDLE_TICK_S = 5.0
"""Intervalo entre passadas quando não há nada a preparar (episódio pronto): só a retentativa de uma janela que falhou
depende do relógio; cursor, abertura e fim de job acordam a fila na hora."""

FAILURE_LOG_REPEAT_S = 60.0
"""Intervalo mínimo entre duas linhas de log da mesma falha: a da pré-carga (a passada falha a cada `PRELOAD_TICK_S`), a do
teto do cache, que roda depois de a janela já estar publicada, e a da janela do cursor interrompida no meio da entrega (o
navegador pede de novo a cada falha). Está aqui, junto da pré-carga, porque foi ela que o criou; quem registra é
`ReviewManager._log_failure`.
"""

SERVER_LOG_NAME = "ui-server.log"
"""Log de diagnóstico do servidor em `.tmp` do trabalho (phase 15, decisão 6): o stderr do servidor em segundo plano é
descartado por `ui start`, então é aqui que a falha de uma janela interrompida deixa a etapa, o código de saída do FFmpeg e o
motivo. A geração anterior fica ao lado, como `<nome>.1`."""

SERVER_LOG_CEILING_BYTES = 1024 * 1024
"""Teto de cada geração do log do servidor (1 MiB). Ao chegar a próxima linha que não cabe, a geração atual substitui a
anterior e recomeça, então o log ocupa no máximo duas vezes este valor em disco."""

SERVER_LOG_LINE_MAX_BYTES = 1024
"""Tamanho máximo de uma linha gravada; o excedente é cortado, para que uma linha nunca sozinha passe do teto."""

PRELOAD_RETRY_S = 20.0
"""Quanto uma janela que falhou na pré-carga espera antes de ser tentada de novo (sem repetir em laço apertado)."""

# --- Áudio contínuo persistido (phase 9, passo 8b) ---
REVIEW_AUDIO_PREROLL_PACKETS = 1
"""Pacotes AAC que o servidor envia ANTES do que cobre o cursor, quando entrega o áudio persistido a partir de um ponto.

O decoder AAC que começa frio (depois do `abort()` do parser, a cada busca) produz o primeiro pacote pela metade, sem a
sobreposição do anterior: com um pacote de pré-roll o seguinte, o que cobre o cursor, sai idêntico ao decode contínuo (provado
amostra a amostra em `tests/test_review_render.py`). O pré-roll cai antes do cursor e nunca é ouvido.
"""

# --- Teto do cache da revisão (phase 9, passo 6) ---
REVIEW_CACHE_CEILING_BYTES = 30 * 1024 ** 3
"""Teto por trabalho do que `.tmp/.review-cache` ocupa: 30 GiB (o "30 GB" da spec, no sentido do Explorer do Windows).

Conta todo arquivo regular direto da árvore (janelas, áudio contínuo e proxies publicados, `.part` em preparo, arquivos em
quarentena, marcador e manifesto). A cada derivado publicado acima dele o cache volta a caber descartando só o que nenhuma versão
exibida usa (`ui/review.py`, `CEILING_DISCARD_ORDER`). Valor inicial, a confirmar ou ajustar depois de medir o cache de um
episódio inteiro (passo 8); persistir sem teto consumiria o disco compartilhado entre os episódios.
"""

MANIFEST_LOCK_WAIT_S = 30.0
"""Quanto se espera a trava entre processos do manifesto do cache (`ui/review.py`, `_manifest_lock`).

O servidor e a CLI (`render full`/`render preview`) leem, alteram e gravam o mesmo manifesto; quem segura a trava só faz E/S
curta e local, então 30 s cobrem uma adoção lenta de cache grande. Vencido o prazo nada é gravado: a CLI segue sem registrar o
derivado (como na pressão de disco, A26) e a interface devolve o erro seguro de reprodução; um manifesto parcial nunca sai.
"""

MANIFEST_LOCK_SUFFIX = "-manifest"
"""Sufixo do mutex nomeado da trava do manifesto: o nome do mutex de posse do trabalho (`instance.presence_name`) mais este,
distinto do `PRESENCE_DATA_SUFFIX` do mapeamento, então nenhum dos três objetos colide."""

MANIFEST_REPLACE_ATTEMPTS = 20
MANIFEST_REPLACE_DELAY_S = 0.05
"""Tentativas e pausa do `os.replace` do manifesto quando o Windows o recusa (`PermissionError`) porque algum leitor o tem
aberto no instante (um antivírus, por exemplo); dentro da trava a espera é curta (até cerca de 1 s) e nenhuma entrada se perde."""

STREAM_FIRST_BYTE_TIMEOUT_S = 30.0
"""Prazo do primeiro byte do stream; sem ele o FFmpeg é encerrado e o pedido responde `PLAYBACK_FAILED`."""

STREAM_STALL_TIMEOUT_S = 30.0
"""Prazo sem o cliente consumir o stream: pausa de mais de 30 s encerra o FFmpeg (F3, passo 2).

É também o prazo de leitura do pedido de um cliente lento (slowloris).
"""

STREAM_CHUNK_BYTES = 64 * 1024
"""Tamanho máximo de cada leitura do FFmpeg repassada ao cliente."""

# --- Entrada HTTP (allowlist da spec) ---
QUERY_MAX_BYTES = 2048
QUERY_VALUE_MAX_CHARS = 32
SOURCE_ID_MAX_CHARS = 64
"""Teto do `source_id` da query do modo Fonte: o padrão de `workdir.validate_source_id` aceita até 64 caracteres."""
# O nome de plano (`plan`) não tem teto próprio aqui: o tamanho (até 64), o alfabeto e os nomes reservados do Windows são de
# `workdir.validate_plan_name`, a fonte única, que o servidor chama antes de qualquer acesso ao disco; nome grande demais é
# `PLAN_NAME_INVALID`, como qualquer outro inválido. Na entrada só valem os tetos gerais (`QUERY_MAX_BYTES`, `BODY_MAX_BYTES`).
BODY_MAX_BYTES = 1024
BODY_DRAIN_MAX_BYTES = 64 * 1024
# Lista de pedidos da revisão (P3, P5 e P6, `POST /api/requests/text`): o único corpo maior que `BODY_MAX_BYTES`. O teto
# cobre `REQUESTS_MAX_ITEMS` pedidos com a nota cheia escapada em JSON (até 6 bytes por caractere fora do ASCII).
REQUESTS_MAX_ITEMS = 50
REQUEST_NOTE_MAX_CHARS = 300
REQUESTS_BODY_MAX_BYTES = 128 * 1024
# Visão geral da fonte no modo Fonte (P2, S2; `ui/overview.py`): tira de quadros e picos do áudio, um FFmpeg por vez no
# servidor, fora das vagas por sessão, com prazo próprio.
STRIP_TILES = 40
STRIP_TILE_HEIGHT = 54
STRIP_TILE_MAX_WIDTH = 160
PEAK_BUCKETS = 600
PEAK_SAMPLE_RATE = 2000
OVERVIEW_STRIP_TIMEOUT_S = 120.0
OVERVIEW_PEAKS_TIMEOUT_S = 300.0
CAPTION_BODY_MAX_BYTES = 4 * 1024
"""Teto do corpo de `POST /api/captions/text` (P7): 200 caracteres de legenda escapados em JSON (até 12 bytes por caractere
fora do plano básico) mais o hash e o nome do plano."""
"""Corpo recusado é lido (até este teto) antes da resposta, para o fechamento da conexão não virar RST."""

DECIMAL_PATTERN = re.compile(r"^[0-9]{1,16}(\.[0-9]{1,12})?$")
"""Decimal finito, sem sinal nem expoente: o formato de `t`, `start` e `end`."""

BODY_VALUE_PATTERN = re.compile(r"^[0-9a-f]{64}$")
"""Valor aceito em campo de corpo JSON: SHA-256 em hexadecimal minúsculo (`plan_sha256`, `sources_fingerprint`)."""

STATIC_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
"""Nome de estático empacotado: sem separador de caminho, então nada sai da pasta `static/`."""

# --- Estado do plano ---
STATE_POLL_INTERVAL_S = 0.25
"""Intervalo da vigia do plano; mudança detectada e estável por dois ciclos é revalidada (no máximo ~1 s)."""

# --- Cabeçalhos de segurança de toda resposta ---
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; media-src 'self' blob:; img-src 'self' blob: data:; frame-ancestors 'none'"
)
"""CSP restritiva e sem script inline (spec, Headers); HSTS não se aplica a HTTP local."""

REFERRER_POLICY = "no-referrer"
