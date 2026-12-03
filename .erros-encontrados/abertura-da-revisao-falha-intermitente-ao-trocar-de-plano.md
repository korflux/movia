# Abertura da revisão falha de forma intermitente depois de trocar de plano na mesma página

- **Data:** 2026-12-03
- **Local:** `src/editor/ui/static/player.js` (abertura da revisão, mensagem "Não foi possível preparar a reprodução. (abertura: Error)"); reproduzido por `scripts/readme_media.py`, passo "vertical".
- **Descrição:** no fim da jornada do gerador de imagens do README (Montagem, trecho, aprovação, Fonte, depois recarregar a página e trocar para o plano `shorts` 9:16 pelo seletor), o player mostra "Não foi possível preparar a reprodução. (abertura: Error)" e o "Tentar de novo" da própria interface não resolve em três tentativas. O erro é do navegador, não da API (não é `ApiError`). Aconteceu em 4 de 8 execuções no macOS (Chrome headless), também com o roteiro original, sem as mudanças desta sessão. O próprio roteiro já citava um caso parecido com cache frio (`2026-11-19-audio-da-revisao-500-na-abertura-com-cache-frio.md`, que não está nesta pasta).
- **Impacto:** médio se acontecer no uso real (a revisão do plano trocado não abre até recarregar); baixo no gerador, que só precisa de nova execução. Não verifiquei no Windows nem no Chrome com interface.
- **Sugestão:** registrar no log do servidor e no console o erro completo da abertura (nome e mensagem, e o `MediaError` do `<video>` se houver) para descobrir a etapa; depois reproduzir com o `tests/e2e/cdp.mjs` trocando de plano depois de uma sessão longa.
- **Relação com a tarefa:** apareceu ao regenerar as imagens do README; não investiguei a causa.
