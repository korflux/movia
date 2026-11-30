"""Interface de revisão no navegador (phase 7): servidor local protegido e instância em segundo plano.

Mapa do pacote:
- `limits`: constantes únicas de segurança e operação (lidas pela CLI, pelo servidor e por `capabilities`);
- `instance`: lado da CLI, `ui start` e `ui stop` e o registro da instância em `.tmp` do trabalho;
- `server`: servidor HTTP local (`python -m editor.ui.server`), rotas, allowlists e cabeçalhos;
- `sessions`: sessões por cookie, teto de sessões simultâneas e processos FFmpeg por sessão;
- `state`: estado do plano (revalidação por arquivo alterado) e a visão entregue à interface;
- `selection`: mapeamento de um intervalo da montagem para segmentos, camadas e legendas e o texto "Copiar para IA";
- `playback`: abertura, relé e encerramento do FFmpeg do stream e do quadro de scrub;
- `usage`: intervalos de uso de cada fonte na montagem, para o modo Fonte;
- `approval`: conferência em segundo plano e selo da aprovação exibida;
- `static/`: HTML, CSS e JS empacotados, a única mídia que o servidor lê do disco.

As escritas editoriais da interface (SEC-01) são duas: a aprovação (`POST /api/approve`, `approval.json` v2) e, desde a 2.20.0, o
texto de uma legenda do plano exibido (`POST /api/captions/text`, `caption_edit.py`, P7).
"""
