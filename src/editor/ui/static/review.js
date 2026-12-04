// Revisao da montagem: MSE reutiliza janelas compostas e uma trilha de audio continua.
// O modulo nao conhece DOM da tela; recebe o video e anuncia estado e regioes ao player.
//
// Entrega progressiva (phase 9, passo 4): a janela do cursor (abertura e busca) chega em fragmentos enquanto o
// servidor codifica e vai ao SourceBuffer a cada bloco, com o cursor liberado no primeiro. A janela so conta como
// pronta (`ready`, timeline) quando a resposta termina normalmente: falha de validacao ou do FFmpeg depois do
// primeiro fragmento interrompe a resposta, o trecho parcial e removido do SourceBuffer (parser reiniciado) e a janela
// e pedida de novo, no maximo `VIDEO_RETRIES` vezes, sem quadro omitido nem repetido (o reenvio refaz a janela inteira
// no mesmo intervalo). Cada janela e anexada com exclusividade (`exclusive`): um parser fMP4 nao admite dois fluxos
// intercalados nem `timestampOffset` no meio de um segmento. A antecipacao segue chegando inteira e validada.
//
// Cobertura do cursor (phase 9, passo 5): a midia nunca avanca alem do que foi pedido sem pedir a janela que cobre o
// cursor. A janela seguinte e pedida quando o cursor entra numa janela pronta (`prepareNext`); se o relogio do elemento
// passa do fim do que esta pronto (a 2x ele corre mais que a janela seguinte, e o audio, que nao para, o leva adiante) o
// quadro sob o cursor nao esta em nenhuma janela pronta e `coverPlayhead` a pede na hora com a prioridade do cursor, em vez
// de esperar uma antecipacao que ja nao e a que ele precisa. Parado esperando dados (`waiting`) na borda da ultima janela,
// a antecipacao em voo e promovida a prioridade do cursor no servidor (`promoteAhead`): fundo pode esperar vaga, quem
// esta com o play parado nao.
//
// Presenca da janela (phase 9, passo 8c): `ready` so diz que a janela ja chegou inteira alguma vez (alimenta a regua da
// timeline); se ela ainda esta no SourceBuffer quem diz e o buffer real (`bufferedWindow`, `coversBuffer`). Retencao, busca rapida
// e a coleta do navegador tiram janelas do buffer sem avisar este modulo, e um estado proprio de "presente" (que existiu) deixava
// a janela do cursor sem ser pedida de novo e a seguinte sem ser antecipada: o vídeo congelava ate o proximo clique (3 em 31
// execucoes do play imediato a 2x). Nao ha mais copia da presenca: toda decisao pergunta ao buffer.
//
// Pre-carga (phase 9, passo 5): o servidor prepara o episodio inteiro em segundo plano. Este modulo so informa o quadro
// do cursor e le as regioes ja prontas (`GET /api/review/status`, a cada `STATUS_POLL_MS` enquanto ha preparo e na hora
// de cada busca) e as entrega a quem desenha a timeline (`onPreload`); a reproducao nunca espera essa consulta.
//
// Audio e busca (phase 9, passo 8b, P21): o quadro de uma busca so aparece quando as DUAS trilhas tem dados no instante, entao
// o caminho critico e o mais lento dos dois pedidos. `seek` pede audio e video juntos (antes o audio so saia depois da janela de
// video, ~1,8 s no S04E41). Com o audio do episodio ja persistido o servidor responde do disco, com
// `X-Editor-Audio-Origin-Frame` (`originFrame`): o arquivo parte da origem do episodio, entao o deslocamento do SourceBuffer e
// `origem - priming` e nao `cursor - priming`, e o material do buffer e o MESMO em qualquer instante, venha de que busca vier.
// Isso permite (1) nao limpar a trilha ao buscar fora do buffer, mantendo o que ja foi tocado (voltar a um trecho tocado nao pede
// nada), e (2) reter o audio em volta da agulha (`AUDIO_KEEP_S`) em vez de largar tudo antes da janela atual. O fluxo do cursor
// (sem `originFrame`, normalizador frio no cursor) continua como antes: cada fluxo e uma origem, o buffer e limpo ao trocar.
// Misturar os dois tipos na mesma trilha nunca acontece (`audioContinuous` diz qual material o buffer tem).
import * as api from './api.js';

/** Quantas vezes a janela do cursor e pedida de novo depois de uma resposta interrompida no meio. */
const VIDEO_RETRIES = 2;
/** Intervalo da consulta de estado da pre-carga enquanto ha preparo, e depois de uma falha dela. */
const STATUS_POLL_MS = 1000, STATUS_RETRY_MS = 2000;
/** Falhas seguidas da consulta de estado depois das quais ela para: a pre-carga e opcional, o play nao depende dela. */
const STATUS_MAX_FAILURES = 3;
/** Segundos de audio do disco que o buffer guarda de cada lado da agulha (16 KB/s: 6 min sao ~5,8 MB, longe da cota). */
const AUDIO_KEEP_S = 180;
/** Menor trecho que vale uma chamada de `remove`: abaixo disso o intervalo nao tem um quadro inteiro (o `retain` a cada ~270 ms chamava `remove` com intervalo vazio). */
const RETAIN_MIN_SPAN_S = 0.1;
/** Folga ao decidir se um instante esta num trecho do buffer: o SourceBuffer arredonda os tempos a microssegundos. */
const RANGE_TOLERANCE_S = 0.025;
/**
 * Intervalo minimo entre duas antecipacoes da MESMA janela depois de uma que TERMINOU (cancelada ou com erro nao conta). Com a
 * presenca decidida pelo buffer, uma janela que acabou de chegar e nao aparece no buffer (a cota a tirou, ou o navegador nao a
 * registrou) seria antecipada de novo a cada fim de carga, num laco sem pausa; o normal e a janela aparecer no buffer e o pedido
 * nunca se repetir, e so a anomalia espera este prazo.
 */
const PREFETCH_COOLDOWN_MS = 1000;

/** Numero de segundos de um indice na razao exata enviada pelo servidor. */
function seconds(frame, rate) { return frame * rate.den / rate.num; }

/** Confere que respostas pertencem a mesma grade e contem o quadro pedido. */
function validWindow(item, frame, rate) {
  return item.firstFrame <= frame && frame < item.endFrame &&
    item.rate.num === rate.num && item.rate.den === rate.den &&
    /^avc1\.[0-9a-f]{6}$/i.test(item.codec ?? '');
}

/** Um evento ou cancelamento, removendo listeners em qualquer desfecho. */
function eventOnce(target, name, signal, errorName = null) {
  return new Promise((resolve, reject) => {
    const clean = () => { target.removeEventListener(name, done); signal?.removeEventListener('abort', cancelled);
      if (errorName) target.removeEventListener(errorName, failed); };
    const done = () => { clean(); resolve(); };
    const cancelled = () => { clean(); reject(new DOMException('Cancelado', 'AbortError')); };
    const failed = () => { clean(); reject(new Error('Falha ao processar mídia.')); };
    if (signal?.aborted) return cancelled();
    target.addEventListener(name, done, {once:true});
    signal?.addEventListener('abort', cancelled, {once:true});
    if (errorName) target.addEventListener(errorName, failed, {once:true});
  });
}

/** Só libera o primeiro append depois de criar todas as trilhas reais da sessão. */
function initialTrackGate(count, signal) {
  let remaining=count, release, fail;
  const wait=new Promise((resolve,reject)=>{release=resolve;fail=reject;});
  // O cancelamento pode ocorrer antes de qualquer fetch informar sua trilha.
  wait.catch(()=>{});
  const abort=()=>fail(new DOMException('Cancelado','AbortError'));
  if(signal.aborted)abort();
  else signal.addEventListener('abort',abort,{once:true});
  return ()=>{
    remaining-=1;
    if(remaining===0){signal.removeEventListener('abort',abort);release();}
    return wait;
  };
}

/** Serializa append e remove de um SourceBuffer, sem aplicar trabalho de uma geracao antiga. */
class BufferQueue {
  constructor(buffer, current, video, rate, signal) {
    this.buffer=buffer;this.current=current;this.video=video;this.rate=rate;this.signal=signal;this.tail=Promise.resolve();
  }
  update(action) {
    return new Promise((resolve,reject)=>{
      const clean=()=>{this.buffer.removeEventListener('updateend',done);this.buffer.removeEventListener('error',failed);
        this.signal?.removeEventListener('abort',cancelled);};
      const done=()=>{clean();resolve();};
      const failed=()=>{clean();reject(new Error('Falha ao processar mídia.'));};
      const cancelled=()=>{clean();reject(new DOMException('Cancelado','AbortError'));};
      if(this.signal?.aborted)return cancelled();
      this.buffer.addEventListener('updateend',done,{once:true});
      this.buffer.addEventListener('error',failed,{once:true});
      this.signal?.addEventListener('abort',cancelled,{once:true});
      try {action();} catch(error) {clean();reject(error);}
    });
  }
  run(action) {
    const task=this.tail.catch(()=>{}).then(async()=>{
      if (!this.current()) throw new DOMException('Cancelado','AbortError');
      if (this.buffer.updating) await eventOnce(this.buffer,'updateend',this.signal,'error');
      if (!this.current()) throw new DOMException('Cancelado','AbortError');
      await action();
      if (!this.current()) throw new DOMException('Cancelado','AbortError');
    });
    this.tail=task;return task;
  }
  append(bytes, offset) {
    return this.run(async()=>{
      if (offset !== undefined) this.buffer.timestampOffset=offset;
      const write=()=>this.update(()=>this.buffer.appendBuffer(bytes));
      try { await write(); }
      catch(error) {
        if (error?.name!=='QuotaExceededError') throw error;
        const end=this.video.currentTime-seconds(1,this.rate);
        if (!(end>0) || !this.buffer.buffered.length || this.buffer.buffered.start(0)>=end) throw error;
        await this.update(()=>this.buffer.remove(0,end));
        await write();
      }
    });
  }
  clear() {
    return this.run(async()=>{
      const ranges=this.buffer.buffered;
      if (!ranges.length) return;
      const end=ranges.end(ranges.length-1);
      await this.update(()=>this.buffer.remove(0,end));
    });
  }
  /** Um novo stream fMP4 exige limpar tambem o parser parcial, nao so os quadros. */
  resetParser(stillCurrent=()=>true) {
    return this.run(async()=>{if(stillCurrent())this.buffer.abort();});
  }
  /** Remove de `[start,end)` o que ja foi anexado de uma janela interrompida, apos reiniciar o parser. */
  discard(start, end) {
    return this.run(async()=>{
      this.buffer.abort();
      const ranges=this.buffer.buffered;
      for(let i=0;i<ranges.length;i++) {
        if(ranges.end(i)>start && ranges.start(i)<end) {await this.update(()=>this.buffer.remove(start,end));return;}
      }
    });
  }
  /** Mantem so `[start,end]`; ignora o que sobra de menos de `RETAIN_MIN_SPAN_S` (nao ha quadro a remover) para nao chamar `remove` vazio. */
  retain(start, end, stillCurrent=()=>true) {
    return this.run(async()=>{
      if(!stillCurrent())return;
      let ranges=this.buffer.buffered;
      if(ranges.length && start-ranges.start(0)>RETAIN_MIN_SPAN_S) {
        const begin=ranges.start(0);
        await this.update(()=>this.buffer.remove(begin,start));
      }
      if(!stillCurrent())return;
      ranges=this.buffer.buffered;
      if(ranges.length && ranges.end(ranges.length-1)-end>RETAIN_MIN_SPAN_S) {
        const finish=ranges.end(ranges.length-1);
        await this.update(()=>this.buffer.remove(end,finish));
      }
    });
  }
}

/** Cria um controlador por página e mantém sua lease independente durante a pausa. */
/**
 * Etiqueta segura de uma falha da reprodução, para a mensagem dizer onde a revisão falhou: o código da API (`PLAYBACK_FAILED`,
 * `HTTP 0`) ou o nome do erro do navegador (`QuotaExceededError`, `TypeError` de rede). Nunca a mensagem do erro, que pode
 * trazer a URL com o vínculo. Criada em 2026-11-29 para os erros relatados no Chrome que não se reproduziram aqui.
 */
export function failureTag(error) {
  if(error instanceof api.ApiError) return error.code || `HTTP ${error.status}`;
  return error?.name || 'Erro';
}

/** Mensagem de falha com a etapa e a etiqueta: "Não foi possível preparar este trecho. (janela: TypeError)". */
export const failureMessage=(message,stage,error)=>`${message} (${stage}: ${failureTag(error)})`;

export function createReviewPlayer({video, onStatus=()=>{}, onRanges=()=>{}, onFrame=()=>{}, onPreload=()=>{}, onMeasuring=()=>{}}) {
  let generation=0, seekGeneration=0, audioGeneration=0, session=null, media=null, objectUrl=null;
  let lifeAbort=null, videoAbort=null, audioAbort=null, audioReader=null;
  let videoQueue=null, audioQueue=null, audioBuffer=null, videoBuffer=null;
  let audioEnded=false, audioEnd=null, audioSampleTime=0, frameCallback=null, shownFrame=null, currentWindow=null, prefetch=null;
  // Audio do disco (P21): o SourceBuffer de audio so tem material do arquivo continuo do servidor (coerente com a linha do tempo
  // em qualquer ponto), e o fluxo vigente comecou em `audioFeedStart` (s): o trecho do buffer que o contem e o que ele alimenta.
  let audioContinuous=false, audioFeedStart=0;
  let openContext=null, heartbeatTimer=null, hiddenContext=null, silentFrom=null;
  // Reabertura interna em curso no mesmo vinculo (`reopen`): enquanto ela dura, `seek` e `play` esperam por ela.
  let reopening=null;
  let ready=[], versionOutdated=false;
  // Medicao do ganho de normalizacao no servidor (phase 15, decisao 14): enquanto dura, o servidor serve o video e o scrub na
  // hora; o audio sai mudo (204) ate a estimativa no PCM e depois com ela (UI-04, 2.23.0). `measuring` e o que o ultimo estado
  // disse, `provisional` diz se o audio ja sai com a estimativa e `heardGain` e o ganho dela (dB). Quando a estimativa chega o
  // audio mudo entra; quando a medicao termina o audio so e reaberto se ainda estava mudo ou se o ganho final e outro.
  let measuring=false, provisional=false, heardGain=null;
  // Quando a antecipacao de cada janela terminou pela ultima vez (primeiro quadro -> relogio em ms), para `PREFETCH_COOLDOWN_MS`.
  let prefetchedAt=new Map();
  // Quadros de uma janela (a maior vista): estima o alcance de um pedido antes de os cabecalhos dizerem o intervalo.
  let windowSpan=0;
  // Janela pedida para cobrir o cursor depois que o relogio passou do que estava pronto (so ate o primeiro fragmento).
  let cursorLoad=null;
  // Consulta de estado da pre-carga: temporizador, ultimo quadro do cursor, se ainda ha preparo, falhas e ordem das respostas.
  let statusTimer=null, statusPending=true, statusFailures=0, statusSeq=0, cursorFrame=0;
  // Fila de anexos exclusivos de janela e o intervalo (em segundos) da janela do cursor que ja tem blocos no
  // SourceBuffer mas ainda nao terminou: ate chegar inteira ou ser descartada, o buffer nao vale como janela.
  let videoTurn=Promise.resolve(), partial=null;
  // APPROVAL_PLAN_CHANGED só é transitório quando veio da abertura da revisão.
  const openFailures=new WeakSet();
  const active=mine=>mine===generation && !lifeAbort?.signal.aborted;
  const status=(kind,message='')=>onStatus({kind,message});
  const publish=()=>onRanges(ready.map(item=>({start:seconds(item.first,session.rate),end:seconds(item.end,session.rate)})));
  const rateOf=info=>({num:info.rate_num,den:info.rate_den});
  const indexAt=t=>Math.max(0,Math.min(Math.ceil(session.duration*session.rate.num/session.rate.den)-1,
    Math.floor(t*session.rate.num/session.rate.den+1e-9)));
  const targetTime=frame=>seconds(frame,session.rate);
  const requestTime=frame=>Math.min(session.duration,
    seconds(frame,session.rate)+seconds(1,session.rate)/2).toFixed(6);
  const contains=(buffer,t)=>{
    if(!buffer)return false;
    for(let i=0;i<buffer.buffered.length;i++) if(buffer.buffered.start(i)<=t && t<buffer.buffered.end(i)) return true;
    return false;
  };
  /** Indice do trecho do buffer que contem `t` (com folga no inicio), ou -1. */
  const rangeIndex=(buffer,t)=>{
    if(!buffer)return -1;
    for(let i=0;i<buffer.buffered.length;i++) if(buffer.buffered.start(i)-RANGE_TOLERANCE_S<=t && t<buffer.buffered.end(i)) return i;
    return -1;
  };
  /** O SourceBuffer de video tem um unico trecho que cobre `[from,to]` (segundos)? Folga de `RANGE_TOLERANCE_S` nas pontas. */
  const coversBuffer=(from,to)=>{
    if(!videoBuffer)return false;
    const ranges=videoBuffer.buffered;
    for(let i=0;i<ranges.length;i++) if(ranges.start(i)-RANGE_TOLERANCE_S<=from && to<=ranges.end(i)+RANGE_TOLERANCE_S) return true;
    return false;
  };
  /** Centro do ultimo quadro da janela: o instante que ela so cobre se a janela chegou ate o fim. */
  const windowTail=item=>targetTime(item.end-1)+seconds(1,session.rate)/2;
  /** A janela que comeca em `first` ja chegou inteira alguma vez E esta inteira no SourceBuffer agora; senao `undefined`. */
  const bufferedWindow=first=>ready.find(item=>item.first===first &&
    coversBuffer(targetTime(item.first)+seconds(1,session.rate)/2,windowTail(item)));
  const notifyAudio=()=>video.dispatchEvent(new Event('review-buffer-change'));
  const cleanupFrame=()=>{
    if(frameCallback!==null && video.cancelVideoFrameCallback) video.cancelVideoFrameCallback(frameCallback);
    frameCallback=null;
  };

  /** Uma versão em transição aguarda o poll, sem reiniciar a lease nem repetir jobs. */
  function waitForVersion(error) {
    if(!(error instanceof api.ApiError)||error.status!==409||
       !(error.code==='PLAN_INVALID'||(error.code==='APPROVAL_PLAN_CHANGED'&&openFailures.has(error))))return false;
    if(!versionOutdated) {
      versionOutdated=true;clearTimeout(heartbeatTimer);cleanupFrame();
      status('version-change','Aguardando atualização do plano.');
    }
    return true;
  }

  /** Renova por página, sem prolongar o vínculo de outra aba com o mesmo cookie. */
  function scheduleHeartbeat(lease, mine) {
    clearTimeout(heartbeatTimer);
    heartbeatTimer=setTimeout(async()=>{
      if(!active(mine)||versionOutdated||session?.lease!==lease)return;
      try {await api.heartbeatReview(lease);}
      catch(error) {if(active(mine)&&session?.lease===lease&&!waitForVersion(error))
        status('error','A revisão expirou. Abra a reprodução novamente.');return;}
      if(active(mine)&&!versionOutdated&&session?.lease===lease)scheduleHeartbeat(lease,mine);
    },30000);
  }
  /** O servidor também expira a lease se pagehide não for entregue. */
  function pagehide(event) {
    if(!session&&!openContext)return;
    hiddenContext=event.persisted ? {context:openContext,time:video.currentTime,playing:!video.paused} : null;
    if(session)void api.closeReview(session.lease,{keepalive:true}).catch(()=>{});
    void dispose();
  }
  /** Uma página restaurada do bfcache abre uma nova lease. */
  function pageshow(event) {
    if(!event.persisted||!hiddenContext)return;
    const saved=hiddenContext;hiddenContext=null;
    void open(saved.context,saved.time).then(()=>saved.playing?play():undefined).catch(error=>status('error',failureMessage('Não foi possível retomar a revisão.','retomada',error)));
  }
  globalThis.addEventListener?.('pagehide',pagehide);
  globalThis.addEventListener?.('pageshow',pageshow);

  /** Finaliza o transporte apenas quando a ultima janela e o audio ja terminaram. */
  async function finishMedia(mine) {
    if(!active(mine)||!session||!currentWindow||!audioEnded||
       seconds(currentWindow.end,session.rate)<session.duration||media?.readyState!=='open') return;
    // Uma janela ainda em entrega nao encerra o MediaSource: os blocos que faltam reabririam o fluxo.
    if(!ready.some(item=>item.first===currentWindow.first)) return;
    if(audioBuffer && audioEnd!==null && audioEnd+audioSampleTime<session.duration) return;
    const window=currentWindow;
    try {
      await Promise.all([videoQueue?.tail,audioQueue?.tail]);
      if(active(mine)&&currentWindow===window&&audioEnded&&media?.readyState==='open'&&
         !videoBuffer?.updating&&!audioBuffer?.updating) media.endOfStream();
    } catch(error) {if(active(mine)&&error?.name!=='AbortError')status('error',failureMessage('Não foi possível concluir a reprodução.','fim',error));}
  }

  /** Mostra somente quadro correspondente a ultima busca; a inscricao antecede currentTime. */
  function reveal(frame, mine, request) {
    cleanupFrame();
    const t=targetTime(frame);
    if(shownFrame===frame && Math.abs(video.currentTime-t)<seconds(1,session.rate)/2) {
      status('ready');onFrame(t);return;
    }
    if (!video.requestVideoFrameCallback) throw new Error('O navegador não permite confirmar o quadro exibido.');
    const callback=(_now,meta)=>{
      if(!active(mine)||request!==seekGeneration)return;
      // O timestamp do navegador pode ter precisão menor que a grade racional;
      // depois de confirmar o quadro, publica sua origem calculada pelo índice solicitado.
      if(Math.abs(meta.mediaTime-t)<seconds(1,session.rate)/2) {frameCallback=null;shownFrame=frame;status('ready');onFrame(t);}
      else frameCallback=video.requestVideoFrameCallback(callback);
    };
    frameCallback=video.requestVideoFrameCallback(callback);
    video.currentTime=t;
  }

  /** Anexo exclusivo: um por vez, em ordem, mesmo que o anterior tenha falhado. */
  function exclusive(task) {
    const run=videoTurn.then(task,task);
    videoTurn=run.catch(()=>{});
    return run;
  }

  /** Confere a janela recebida contra a grade e cria o SourceBuffer de video com o codec do cabecalho. */
  function acceptWindow(item,frame,mine) {
    if(!validWindow(item,frame,session.rate)) throw new Error('Metadados de vídeo inválidos.');
    windowSpan=Math.max(windowSpan,item.endFrame-item.firstFrame);
    if(!videoBuffer) {
      const mime=`video/mp4; codecs="${item.codec}"`;
      if(!MediaSource.isTypeSupported(mime)) throw new Error('Formato de vídeo não suportado.');
      videoBuffer=media.addSourceBuffer(mime);
      videoQueue=new BufferQueue(videoBuffer,()=>active(mine),video,session.rate,lifeAbort.signal);
    }
  }

  /** Registra a janela inteira e validada como pronta (timeline, MSE e fim da midia). */
  function markReady(item,mine) {
    if(!active(mine)) return;
    if(!ready.some(x=>x.first===item.firstFrame&&x.end===item.endFrame)) ready.push({first:item.firstFrame,end:item.endFrame});
    ready.sort((a,b)=>a.first-b.first);publish();notifyAudio();
    void finishMedia(mine);
  }

  /** Janela inteira de uma vez (antecipacao): o servidor so responde depois de validar e publicar. */
  async function loadWholeVideo(frame,mine,signal,priority) {
    const item=await api.getReviewVideo(session.lease,frame,signal,priority);
    if(!active(mine)||signal.aborted) throw new DOMException('Cancelado','AbortError');
    acceptWindow(item,frame,mine);
    await exclusive(async()=>{
      if(!active(mine)||signal.aborted) throw new DOMException('Cancelado','AbortError');
      await videoQueue.append(item.bytes,seconds(item.firstFrame,session.rate));
    });
    if(!active(mine)||signal.aborted) throw new DOMException('Cancelado','AbortError');
    markReady(item,mine);
    return {first:item.firstFrame,end:item.endFrame};
  }

  /**
   * Anexa o corpo da janela bloco a bloco, com exclusividade. `onData` avisa o primeiro bloco anexado. Qualquer falha
   * (rede, resposta interrompida, cancelamento) remove o que ja foi anexado da janela e reinicia o parser antes de subir.
   */
  function appendWindowStream(item,mine,signal,onData) {
    return exclusive(async()=>{
      if(!active(mine)||signal.aborted) throw new DOMException('Cancelado','AbortError');
      const start=seconds(item.firstFrame,session.rate), end=seconds(item.endFrame,session.rate);
      const reader=item.body.getReader();
      const queue=videoQueue, mark={start,end};
      let first=true;
      try {
        for(;;) {
          const chunk=await reader.read();
          if(!active(mine)||signal.aborted) throw new DOMException('Cancelado','AbortError');
          if(chunk.done) break;
          if(first) partial=mark;
          await queue.append(chunk.value,first ? start : undefined);
          if(!active(mine)||signal.aborted) throw new DOMException('Cancelado','AbortError');
          if(first) {first=false;onData();}
        }
        if(first) throw new Error('A janela de vídeo chegou vazia.');
        if(partial===mark) partial=null;
      } catch(error) {
        // O parcial nunca fica: sem ele o buffer nao anuncia quadros de uma janela que nao chegou inteira.
        try {await reader.cancel();} catch {}
        if(partial===mark) {
          try {await queue.discard(start,end);} catch {}
          if(partial===mark) partial=null;
        }
        throw error;
      } finally {try {reader.releaseLock();} catch {}}
    });
  }

  /**
   * Janela do cursor em entrega progressiva: resolve no primeiro bloco anexado (o cursor ja pode mostrar o quadro) e
   * segue em segundo plano ate a resposta terminar normalmente, quando a janela vira pronta. Resposta interrompida
   * no meio descarta o parcial e pede a janela de novo (`VIDEO_RETRIES`); acima disso, ou em erro de API, falha.
   */
  function loadStreamedVideo(frame,mine,signal,trackReady) {
    let delivered=false, resolveFirst, rejectFirst, gate=trackReady;
    const firstData=new Promise((ok,fail)=>{resolveFirst=ok;rejectFirst=fail;});
    const run=(async()=>{
      for(let attempt=0;;attempt++) {
        try {
          const item=await api.openReviewVideo(session.lease,frame,signal,'foreground');
          if(!active(mine)||signal.aborted) {try {await item.body.cancel();} catch {} throw new DOMException('Cancelado','AbortError');}
          try {acceptWindow(item,frame,mine);} catch(error) {try {await item.body.cancel();} catch {} throw error;}
          if(gate) {const wait=gate;gate=null;await wait();}
          await appendWindowStream(item,mine,signal,()=>{
            if(!delivered) {delivered=true;resolveFirst({first:item.firstFrame,end:item.endFrame});}
          });
          markReady(item,mine);
          return;
        } catch(error) {
          const stopped=!active(mine)||signal.aborted||error?.name==='AbortError';
          // Erro de API (409 de versao, 500) e erro de formato nao melhoram repetindo; so a resposta interrompida.
          if(stopped||error instanceof api.ApiError||attempt>=VIDEO_RETRIES||error?.message==='Metadados de vídeo inválidos.'||
             error?.message==='Formato de vídeo não suportado.') throw error;
        }
      }
    })();
    run.catch(error=>{
      if(!delivered) {rejectFirst(error);return;}
      if(!active(mine)||signal.aborted||error?.name==='AbortError') return;
      if(waitForVersion(error)) return;
      status('error',failureMessage('Não foi possível preparar este trecho.','janela',error));
    });
    return firstData;
  }

  /** Carrega a janela do quadro: o cursor (`foreground`) em entrega progressiva, a antecipacao inteira. */
  async function loadVideo(frame,mine,signal,priority='foreground',trackReady=null) {
    if(priority==='foreground') return loadStreamedVideo(frame,mine,signal,trackReady);
    return loadWholeVideo(frame,mine,signal,priority);
  }

  /** Solicita apenas a janela seguinte, depois de a atual estar pronta. */
  function prepareNext(window,mine) {
    // A janela seguinte que ja chega em fragmentos (promovida ao cursor ou pedida por uma busca) nao e pedida de novo.
    const arriving=partial&&partial.start<=targetTime(window.end)&&targetTime(window.end)<partial.end;
    if(!active(mine)||versionOutdated||!window || prefetch || bufferedWindow(window.end) || arriving ||
       seconds(window.end,session.rate)>=session.duration || Date.now()-(prefetchedAt.get(window.end) ?? -Infinity)<PREFETCH_COOLDOWN_MS)return;
    const controller=new AbortController();
    prefetch={controller,frame:window.end};
    loadVideo(window.end,mine,controller.signal,'ahead').then(()=>{prefetchedAt.set(window.end,Date.now());}).catch(error=>{
      if(!active(mine)||controller.signal.aborted||error?.name==='AbortError')return;
      if(waitForVersion(error))return;
      status('error',failureMessage('Não foi possível preparar o próximo trecho.','próxima janela',error));
    }).finally(()=>{if(prefetch?.controller===controller){prefetch=null;onProgress();}});
  }

  /** Descarta a antecipação antiga também no servidor, salvo adoção por outra página. */
  function cancelAhead() {
    if(!prefetch)return;
    const old=prefetch;prefetch=null;old.controller.abort();
    if(session)void api.cancelReviewAhead(session.lease,old.frame).catch(()=>{});
  }

  /** O pedido `request` (janela que comeca em `request.frame`) e a que o quadro `frame` espera: o do fim da anterior ou dentro dela. */
  const reaches=(request,frame)=>windowSpan>0&&request.frame-1<=frame&&frame<request.frame+windowSpan;

  /** Falha de um pedido de janela que o cursor espera: versao em transicao aguarda o poll; o resto e erro seguro. */
  function windowFailed(error,mine,signal) {
    if(!active(mine)||signal.aborted||error?.name==='AbortError')return;
    if(waitForVersion(error))return;
    status('error',failureMessage('Não foi possível preparar este trecho.','janela',error));
  }

  /**
   * A antecipacao em voo e o que o cursor espera: pede a mesma janela de novo com a prioridade do cursor e so entao larga a
   * antecipacao. No servidor o pedido novo adota o job (nao ha segundo render) e o FFmpeg dele volta a prioridade normal e
   * passa a recolher vaga de fundo; a ordem (novo antes de largar) mantem o interesse da pagina no job sem intervalo.
   */
  function promoteAhead(mine) {
    const old=prefetch;
    if(!old||old.promoted||!active(mine)||versionOutdated)return;
    const controller=new AbortController(), entry={controller,frame:old.frame,promoted:true};
    prefetch=entry;
    loadVideo(old.frame,mine,controller.signal,'foreground').catch(error=>windowFailed(error,mine,controller.signal))
      .finally(()=>{if(prefetch===entry){prefetch=null;onProgress();}});
    old.controller.abort();
  }

  /** Pede a janela que cobre o quadro do cursor quando nada pronto, em chegada ou em voo a cobre (cursor passou do pedido). */
  function startCursorLoad(frame,mine) {
    if(!active(mine)||versionOutdated||!videoAbort)return;
    if(cursorLoad&&Math.abs(frame-cursorLoad.frame)<Math.max(windowSpan,1))return;
    const signal=videoAbort.signal, entry={frame};
    cursorLoad=entry;
    loadVideo(frame,mine,signal,'foreground').then(window=>{
      if(active(mine)&&!signal.aborted){currentWindow=window;notifyAudio();}
    }).catch(error=>windowFailed(error,mine,signal)).finally(()=>{if(cursorLoad===entry)cursorLoad=null;});
  }

  /**
   * O quadro sob o cursor nao esta em nenhuma janela pronta. Se a janela dele ainda chega em fragmentos nada a fazer; se o que
   * o cursor espera e a antecipacao em voo, ela sobe para a prioridade do cursor; senao a janela e pedida na hora.
   */
  function coverPlayhead(frame,mine) {
    if(!active(mine)||versionOutdated)return;
    const t=targetTime(frame);
    if(partial&&partial.start<=t&&t<partial.end)return;
    if(prefetch&&reaches(prefetch,frame)){promoteAhead(mine);return;}
    startCursorLoad(frame,mine);
  }

  /** O elemento parou por falta de dados: o que o cursor espera passa a ser prioridade do cursor, no servidor tambem. */
  function onStall() {
    finishAudioIfNeeded();
    if(!session||video.paused||versionOutdated)return;
    const frame=indexAt(video.currentTime);
    if(prefetch&&reaches(prefetch,frame))promoteAhead(generation);
    else onProgress();
  }

  /** Drena AAC progressivamente ate o limite de video preparado; pausa mantem a mesma leitura. */
  async function pumpAudio(response,mine,controller,firstAppend,firstGate=Promise.resolve(),continuous=false,feedStart=0) {
    const reader=response.body.getReader();audioReader=reader;
    try {
      let first=true;
      while(active(mine)&&!controller.signal.aborted) {
        const next=currentWindow && bufferedWindow(currentWindow.end);
        const limit=currentWindow ? seconds(next?.end ?? currentWindow.end,session.rate) : 0;
        const buffered=audioBuffer?.buffered;
        // Do disco o buffer pode ter trechos antigos adiante do fluxo: o que vale e onde o fluxo chegou, o fim do trecho que
        // contem o comeco dele (a trilha do cursor tem um trecho so, o ultimo).
        const fed=continuous ? rangeIndex(audioBuffer,feedStart) : -1;
        const end=fed>=0 ? buffered.end(fed) : buffered?.length && !continuous ? buffered.end(buffered.length-1) : 0;
        const finalWindow=currentWindow && seconds(next?.end ?? currentWindow.end,session.rate)>=session.duration;
        if(!first && (limit<=0 || (end>=limit && !finalWindow))) {
          await eventOnce(video,'review-buffer-change',controller.signal);
          continue;
        }
        const chunk=await reader.read();
        if(!active(mine)||controller.signal.aborted) throw new DOMException('Cancelado','AbortError');
        if(chunk.done) {
          if(first) throw new Error('O áudio terminou antes do primeiro fragmento.');
          const finalRanges=audioBuffer?.buffered;
          audioEnded=true;audioEnd=finalRanges?.length ? finalRanges.end(finalRanges.length-1) : 0;
          firstAppend.resolve();notifyAudio();void finishMedia(mine);break;
        }
        if(first)await firstGate;
        if(!active(mine)||controller.signal.aborted) throw new DOMException('Cancelado','AbortError');
        // O arquivo do disco parte da origem do episodio (`originFrame`), o fluxo do cursor parte do proprio cursor.
        const offset=first ? seconds(response.originFrame ?? response.firstFrame,session.rate)-response.primingSamples*
          response.primingTimeBase.num/response.primingTimeBase.den : undefined;
        await audioQueue.append(chunk.value,offset);
        if(!active(mine)||controller.signal.aborted) throw new DOMException('Cancelado','AbortError');
        first=false;firstAppend.resolve();
      }
    } catch(error) {
      firstAppend.reject(error);
      if(active(mine)&&!controller.signal.aborted&&error?.name!=='AbortError'&&!waitForVersion(error))
        status('error',failureMessage('Não foi possível reproduzir o áudio.','áudio',error));
    } finally {if(audioReader===reader)audioReader=null;try{reader.releaseLock();}catch{}}
  }

  function finishAudioIfNeeded() {
    if(!audioEnded||!audioBuffer||audioEnd===null||video.currentTime+audioSampleTime<audioEnd)return;
    if(audioBuffer.updating)return;
    try {silentFrom=indexAt(audioEnd);media.removeSourceBuffer(audioBuffer);audioBuffer=null;audioQueue=null;audioContinuous=false;void finishMedia(generation);}
    catch(error) {status('error',failureMessage('Não foi possível concluir o áudio.','fim do áudio',error));}
  }
  /**
   * Ao cruzar uma emenda, promove a janela pronta e prepara somente a seguinte. Cursor fora de qualquer janela pronta e
   * fora da que chega em fragmentos e o caso em que o relogio passou do que foi pedido: a janela dele e pedida na hora.
   */
  function onProgress() {
    notifyAudio();
    if(!session || video.paused) return;
    const frame=indexAt(video.currentTime);
    cursorFrame=frame;
    // O audio do disco se retem em volta da agulha, haja ou nao janela de video pronta sob ela.
    if(audioContinuous) trimAudioAround(video.currentTime,generation);
    const window=ready.find(item=>item.first<=frame&&frame<item.end);
    // Janela "pronta" que ja saiu do buffer (do cursor ate o fim dela) nao serve: pede-se de novo, como a que nunca chegou.
    if(!window || !coversBuffer(video.currentTime,windowTail(window))) {coverPlayhead(frame,generation);return;}
    currentWindow=window;
    void finishMedia(generation);
    if(!prefetch) void retainVideo(window,generation);
    const mine=generation, start=seconds(window.first,session.rate);
    if(!audioContinuous && audioQueue && audioBuffer.buffered.length && audioBuffer.buffered.start(0)<start) {
      void audioQueue.retain(start,session.duration,()=>currentWindow===window).catch(error=>{
        if(active(mine)&&error?.name!=='AbortError')status('error',failureMessage('Não foi possível liberar o áudio.','buffer de áudio',error));
      });
    }
    prepareNext(window,generation);
  }

  /**
   * Audio do disco: guarda so `[agulha - AUDIO_KEEP_S, agulha + AUDIO_KEEP_S]`. O que ja foi tocado fica ate la, entao voltar a um
   * trecho recente nao pede nada, e a memoria do audio nao cresce com o episodio. So enfileira a remocao quando algum trecho do
   * buffer passa do limite por mais que `RETAIN_MIN_SPAN_S` (a fila de anexos e unica, uma tarefa vazia a cada 270 ms a atrasaria).
   */
  function trimAudioAround(t,mine) {
    if(!audioQueue||!audioBuffer?.buffered.length)return;
    const ranges=audioBuffer.buffered, from=Math.max(0,t-AUDIO_KEEP_S), to=t+AUDIO_KEEP_S;
    if(from-ranges.start(0)<=RETAIN_MIN_SPAN_S && ranges.end(ranges.length-1)-to<=RETAIN_MIN_SPAN_S)return;
    void audioQueue.retain(from,to,()=>active(mine)).catch(error=>{
      if(active(mine)&&error?.name!=='AbortError')status('error',failureMessage('Não foi possível liberar o áudio.','buffer de áudio',error));
    });
  }

  /** Mantém em MSE a janela atual e, se disponível, a seguinte; o disco conserva as revisitáveis. */
  async function retainVideo(window,mine) {
    const next=bufferedWindow(window.end);
    const start=seconds(window.first,session.rate);
    const end=seconds(next?.end ?? window.end,session.rate);
    try {
      await videoQueue.retain(start,end,()=>currentWindow===window);
    } catch(error) {if(active(mine)&&error?.name!=='AbortError')status('error',failureMessage('Não foi possível liberar o vídeo.','buffer de vídeo',error));}
  }
  video.addEventListener('timeupdate',finishAudioIfNeeded);
  video.addEventListener('timeupdate',onProgress);
  video.addEventListener('waiting',onStall);
  video.addEventListener('play',notifyAudio);

  /**
   * O audio da busca precisa de um fluxo novo? Fluxo do cursor: so quando o instante nao esta no que foi preparado. Audio do
   * disco: o buffer vale em qualquer ponto, mas so o trecho que o fluxo vigente alimenta continua crescendo, entao um instante
   * fora desse trecho (inclusive num trecho antigo que o buffer ainda tem) pede de novo, do cursor (do disco, em milissegundos).
   */
  function audioNeeded(target) {
    if(!session.audio)return false;
    if(!audioBuffer)return true;
    if(!audioContinuous)return !contains(audioBuffer,target);
    const at=rangeIndex(audioBuffer,target);
    return at<0||at!==rangeIndex(audioBuffer,audioFeedStart);
  }

  /**
   * Abre um fluxo de audio no quadro `frame`. O pedido sai antes de qualquer limpeza do buffer: o servidor (disco ou FFmpeg)
   * trabalha enquanto o fluxo anterior termina, e o que o `seek` esperava do audio e o cabecalho, nao a limpeza. So depois
   * da resposta se sabe de que tipo ela e: do disco sobre buffer do disco nao limpa (material coerente), qualquer outra troca
   * de origem limpa; o parser e reiniciado antes do deslocamento novo em todos os casos.
   */
  async function startAudio(frame,mine,trackReady=null) {
    const epoch=++audioGeneration;
    audioAbort?.abort();
    audioEnded=false;audioEnd=null;
    const controller=new AbortController();audioAbort=controller;
    const request=api.getReviewAudio(session.lease,requestTime(frame),controller.signal);
    request.catch(()=>{});
    if(audioReader) {try{await audioReader.cancel();}catch{}}
    if(!active(mine)||epoch!==audioGeneration) throw new DOMException('Cancelado','AbortError');
    const response=await request;
    if(!active(mine)||controller.signal.aborted||epoch!==audioGeneration) throw new DOMException('Cancelado','AbortError');
    const continuous=response!==null && response.originFrame!==null;
    if(audioQueue && !(continuous && audioContinuous)) await audioQueue.clear();
    if(!active(mine)||epoch!==audioGeneration) throw new DOMException('Cancelado','AbortError');
    if(audioQueue) await audioQueue.resetParser(()=>epoch===audioGeneration);
    if(!active(mine)||epoch!==audioGeneration) throw new DOMException('Cancelado','AbortError');
    if(response===null) {
      audioEnded=true;
      silentFrom=frame;
      if(audioBuffer) {media.removeSourceBuffer(audioBuffer);audioBuffer=null;audioQueue=null;}
      audioContinuous=false;
      if(trackReady)await trackReady();
      void finishMedia(mine);
      return;
    }
    if(response.firstFrame!==frame||response.rate.num!==session.rate.num||response.rate.den!==session.rate.den||
       !/^mp4a\.40\.\d+$/.test(response.codec??'')) throw new Error('Metadados de áudio inválidos.');
    audioSampleTime=response.primingTimeBase.num/response.primingTimeBase.den;
    silentFrom=null;
    audioContinuous=continuous;audioFeedStart=targetTime(frame);
    if(!audioBuffer) {
      const mime=`audio/mp4; codecs="${response.codec}"`;
      if(!MediaSource.isTypeSupported(mime))throw new Error('Formato de áudio não suportado.');
      audioBuffer=media.addSourceBuffer(mime);audioQueue=new BufferQueue(audioBuffer,()=>active(mine),video,session.rate,lifeAbort.signal);
    }
    let resolve,reject;const first=new Promise((ok,fail)=>{resolve=ok;reject=fail;});
    const firstGate=trackReady ? trackReady() : Promise.resolve();
    void pumpAudio(response,mine,controller,{resolve,reject},firstGate,continuous,audioFeedStart);
    await first;
  }

  /** Agenda a proxima consulta de estado, salvo sem preparo pendente, sem vinculo ou com a versao em transicao. */
  function scheduleStatus(mine,delay=STATUS_POLL_MS) {
    clearTimeout(statusTimer);statusTimer=null;
    if(!active(mine)||versionOutdated||!session||!statusPending)return;
    statusTimer=setTimeout(()=>{void pollStatus(mine);},delay);
  }

  /**
   * Informa ao servidor o quadro do cursor e le as regioes ja prontas do episodio. So a resposta mais nova vale (`statusSeq`).
   * A pre-carga e opcional: falha da consulta nunca vira erro de reproducao, repete mais devagar e, depois de
   * `STATUS_MAX_FAILURES` falhas seguidas, para; so o plano que mudou (409) entra no fluxo de versao em transicao.
   */
  async function pollStatus(mine) {
    clearTimeout(statusTimer);statusTimer=null;
    if(!active(mine)||versionOutdated||!session)return;
    const lease=session.lease, rate=session.rate, seq=++statusSeq;
    const frame=video.paused ? cursorFrame : indexAt(video.currentTime);
    let delay=STATUS_POLL_MS;
    try {
      const info=await api.getReviewStatus(lease,frame);
      if(!active(mine)||session?.lease!==lease||seq!==statusSeq)return;
      statusFailures=0;statusPending=info.preparing;
      onPreload(info.ranges.map(([first,end])=>({start:seconds(first,rate),end:seconds(end,rate)})),
        {ready:info.ready,total:info.total});
      const finished=measuring&&!info.measuring;
      const estimated=info.gain_provisional===true, started=estimated&&!provisional;
      const regain=finished&&heardGain!==null&&info.audio_gain_db!==heardGain;
      provisional=estimated;heardGain=estimated?info.audio_gain_db:(info.measuring?heardGain:null);
      // S4: o andamento da medição chega a cada consulta enquanto ela roda, não só quando o estado muda.
      if(measuring!==info.measuring){measuring=info.measuring;onMeasuring(measuring,info.measuring_progress??null,estimated);}
      else if(measuring)onMeasuring(true,info.measuring_progress??null,estimated);
      if(started||finished)void resumeAudio(mine,{regain});
    } catch(error) {
      if(!active(mine)||session?.lease!==lease||seq!==statusSeq)return;
      if(waitForVersion(error))return;
      if(++statusFailures>=STATUS_MAX_FAILURES)return;
      delay=STATUS_RETRY_MS;
    }
    scheduleStatus(mine,delay);
  }

  /**
   * O ganho do audio ficou disponivel (a estimativa chegou ou a medicao terminou): o audio, que saiu mudo (204) ate ali,
   * precisa entrar com ele. Um `SourceBuffer` de audio nao entra num `MediaSource` que ja recebeu video, entao reabre a
   * reproducao na posicao atual, no mesmo vinculo e mantendo o play, como a busca para antes de um trecho silencioso faz
   * (`seek`); nao recarrega a pagina e as janelas ja prontas vem do cache do servidor. Sem audio mudo (ja ha buffer) ou com o
   * vinculo trocado nada acontece, salvo `regain`: o audio tocava com a estimativa e o ganho final e outro, entao reabre.
   */
  async function resumeAudio(mine,{regain=false}={}) {
    if(!session||!session.audio||(audioBuffer&&!regain)||!active(mine)||versionOutdated||!openContext)return;
    const wasPlaying=!video.paused, at=video.currentTime, context=openContext;
    try {
      await reopen(context,at);
      if(wasPlaying)await play();
    } catch(error) {
      if(active(mine)&&error?.name!=='AbortError'&&!waitForVersion(error))
        status('error',failureMessage('Não foi possível reproduzir o áudio.','reabertura do áudio',error));
    }
  }

  /** Consulta agora (busca, abertura): o cursor mudou e a fila de pre-carga do servidor deve se reordenar sem esperar o intervalo. */
  function pollStatusNow(mine) {
    statusPending=true;statusFailures=0;
    void pollStatus(mine);
  }

  async function dispose({retainLease=false}={}) {
    const old=session, oldReader=audioReader, oldUrl=objectUrl, oldMedia=media;
    const oldBuffers=[videoBuffer,audioBuffer].filter(Boolean);
    clearTimeout(heartbeatTimer);heartbeatTimer=null;
    clearTimeout(statusTimer);statusTimer=null;statusSeq+=1;statusPending=true;statusFailures=0;
    generation+=1;seekGeneration+=1;audioGeneration+=1;lifeAbort?.abort();videoAbort?.abort();audioAbort?.abort();
    cancelAhead();cleanupFrame();
    video.pause();video.removeAttribute('src');video.load();
    if(oldMedia?.readyState==='open') {
      for(const buffer of oldBuffers) {
        try {if(buffer.updating)buffer.abort();oldMedia.removeSourceBuffer(buffer);}catch{}
      }
    }
    if(oldUrl)URL.revokeObjectURL(oldUrl);
    session=null;media=null;objectUrl=null;videoBuffer=null;audioBuffer=null;videoQueue=null;audioQueue=null;
    audioReader=null;audioContinuous=false;audioFeedStart=0;
    currentWindow=null;shownFrame=null;silentFrom=null;ready=[];prefetchedAt=new Map();versionOutdated=false;onRanges([]);onPreload([],null);
    if(measuring){measuring=false;onMeasuring(false);}
    // A reabertura do mesmo vinculo (`retainLease`, a de `resumeAudio`) guarda o que ja se ouve; outra versao recomeca.
    if(!retainLease){provisional=false;heardGain=null;}
    videoTurn=Promise.resolve();partial=null;windowSpan=0;cursorLoad=null;cursorFrame=0;
    if(oldReader) {try{await oldReader.cancel();}catch{}}
    if(old&&!retainLease) {try{await api.closeReview(old.lease);}catch{}}
    return retainLease ? old?.lease ?? null : null;
  }

  async function open(context,t,{retainLease=false}={}) {
    let previousLease=await dispose({retainLease});
    openContext=context;const mine=++generation;lifeAbort=new AbortController();status('preparing','Preparando reprodução');
    try {
      let info;
      try {info=await api.openReview({...context,t:Number(t).toFixed(6)},lifeAbort.signal);}
      catch(error) {if(error instanceof api.ApiError)openFailures.add(error);throw error;}
      if(!active(mine)) {try{await api.closeReview(info.lease);}catch{};throw new DOMException('Cancelado','AbortError');}
      // O vínculo novo protege o cache da versão enquanto o antigo é liberado.
      if(previousLease) {try{await api.closeReview(previousLease);}catch{};previousLease=null;}
      if(!active(mine)) {try{await api.closeReview(info.lease);}catch{};throw new DOMException('Cancelado','AbortError');}
      const rate=rateOf(info);
      session={lease:info.lease,rate,duration:info.duration_s,audio:info.audio};
      cursorFrame=info.first_frame;
      scheduleHeartbeat(info.lease,mine);
      audioEnded=!info.audio;audioEnd=null;silentFrom=info.audio ? null : info.first_frame;
      if(typeof info.lease!=='string'||!info.lease||typeof info.audio!=='boolean'||
         !Number.isSafeInteger(rate.num)||!Number.isSafeInteger(rate.den)||rate.num<=0||rate.den<=0||
         !Number.isSafeInteger(info.first_frame)||info.first_frame<0||!Number.isFinite(info.duration_s)||
         !(info.duration_s>0)||seconds(info.first_frame,rate)>=info.duration_s) throw new Error('Dados de revisão inválidos.');
      media=new MediaSource();objectUrl=URL.createObjectURL(media);video.src=objectUrl;
      await eventOnce(media,'sourceopen',lifeAbort.signal);
      media.duration=session.duration;
      videoAbort=new AbortController();
      const trackReady=initialTrackGate(session.audio ? 2 : 1,lifeAbort.signal);
      const videoTask=loadVideo(info.first_frame,mine,videoAbort.signal,'foreground',trackReady).then(window=>{
        if(active(mine)){currentWindow=window;notifyAudio();reveal(info.first_frame,mine,++seekGeneration);void finishMedia(mine);}
      });
      const audioTask=session.audio ? startAudio(info.first_frame,mine,trackReady) : Promise.resolve();
      await Promise.all([videoTask,audioTask]);
      // A pre-carga ja comecou no servidor com a abertura; daqui em diante o navegador so informa o cursor e le o estado.
      pollStatusNow(mine);
      return {firstFrame:info.first_frame,rate,duration:session.duration};
    } catch(error) {
      if(active(mine)) await dispose();
      throw error;
    } finally {
      if(previousLease) {try{await api.closeReview(previousLease);}catch{}}
    }
  }

  /**
   * Reabre no mesmo vinculo (a busca depois do fim ou antes de um trecho silencioso, e `resumeAudio`). Quem chama `seek` ou
   * `play` durante a reabertura (as setas do teclado, o play do player) espera por ela em `requireSession`, nas duas metades:
   * antes da resposta do servidor a sessao e nula (`open` comeca com `dispose`) e a busca falharia com "Revisão não
   * iniciada."; depois dela a sessao ja existe, mas a busca cancelaria (`videoAbort`) a primeira janela da propria reabertura,
   * que entao falharia e descartaria a sessao sem aviso.
   */
  function reopen(context,t) {
    const pending=open(context,t,{retainLease:true});
    reopening=pending;
    const clear=()=>{if(reopening===pending)reopening=null;};
    pending.then(clear,clear);
    return pending;
  }
  /** Espera a reabertura interna em curso e garante a sessao; sem sessao depois dela (falhou ou foi cancelada), falha. */
  // ponytail: espera sem prazo; se uma reabertura travar, as buscas e o play travam junto com ela (antes falhavam na hora). Dar prazo a `open` quando isso aparecer.
  async function requireSession() {
    while(reopening) {try{await reopening;}catch{}}
    if(!session)throw new Error('Revisão não iniciada.');
  }

  async function seek(t) {
    await requireSession();
    const frame=indexAt(t);
    // Ao voltar antes de um trecho silencioso, o novo MediaSource admite a trilha antes do primeiro append.
    if(media.readyState==='ended' || (!audioBuffer && silentFrom!==null && frame<silentFrom)) {
      const wasPlaying=!video.paused, context=openContext;
      await reopen(context,t);
      if(wasPlaying)await play();
      return;
    }
    const mine=generation,request=++seekGeneration,target=targetTime(frame);
    videoAbort?.abort();videoAbort=new AbortController();cancelAhead();cursorLoad=null;cursorFrame=frame;
    pollStatusNow(mine);
    status('preparing','Preparando reprodução');
    // Quadro numa janela do cursor ainda em entrega (interrompida por esta busca, que remove o parcial) nao conta como
    // carregado: a janela e pedida de novo, e o anexo dela espera, na fila exclusiva, o descarte do parcial.
    const inPartial=partial!==null&&partial.start<=target&&target<partial.end;
    const loading=inPartial||!contains(videoBuffer,target);
    // A janela de antes da busca deixa de limitar o audio: com o pedido de audio saindo junto com o de video, o fluxo novo
    // leria o audio ate o fim da janela antiga (a busca para tras anexou 200 s de audio do disco nos 100 ms antes de a janela
    // chegar, ocupando a fila e a thread principal) em vez de esperar a janela do cursor (sem janela, o fluxo so anexa o primeiro bloco).
    if(loading) currentWindow=null;
    // Audio e video saem juntos (P21): o quadro so aparece com as duas trilhas, e o audio nao espera a janela de video.
    if(audioNeeded(target)) void startAudio(frame,mine).catch(error=>{
      if(active(mine)&&request===seekGeneration&&error?.name!=='AbortError'&&!waitForVersion(error))
        status('error',failureMessage('Não foi possível reproduzir o áudio.','áudio da busca',error));
    });
    if(loading) currentWindow=await loadVideo(frame,mine,videoAbort.signal);
    else currentWindow=ready.find(item=>item.first<=frame&&frame<item.end) ?? currentWindow;
    if(!active(mine)||request!==seekGeneration)return;
    await retainVideo(currentWindow,mine);
    if(!active(mine)||request!==seekGeneration)return;
    reveal(frame,mine,request);
    void finishMedia(mine);
    if(!video.paused)prepareNext(currentWindow,mine);
  }
  async function play() {await requireSession();await video.play();prepareNext(currentWindow,generation);notifyAudio();}
  function pause() {video.pause();}
  function release() {globalThis.removeEventListener?.('pagehide',pagehide);globalThis.removeEventListener?.('pageshow',pageshow);video.removeEventListener('timeupdate',finishAudioIfNeeded);video.removeEventListener('timeupdate',onProgress);video.removeEventListener('waiting',onStall);video.removeEventListener('play',notifyAudio);return dispose();}
  function snap(t) {return session ? targetTime(indexAt(t)) : t;}
  return {open,seek,play,pause,dispose,release,snap,waitForVersion,waitingForVersion:()=>versionOutdated,
    hasSession:()=>session!==null||reopening!==null};
}
