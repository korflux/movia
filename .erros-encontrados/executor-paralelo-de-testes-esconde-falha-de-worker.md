# Executor paralelo de testes informa sucesso quando um worker quebra

- **Data:** 2026-12-03
- **Local:** `scripts/run_tests_parallel.py`, `main()` (funções internas `worker` e `take` e o resumo final).
- **Descrição:** se `run_module` levanta exceção (por exemplo, `OSError` ao abrir o log), a thread do worker morre só com o traceback no stderr e o módulo nunca entra em `results`. O resumo final diz "0 módulos ... 0 com falha" e o processo sai com código 0. Reproduzido passando um nome de módulo inválido (27 nomes colados num argumento só, o que gerou "File name too long"). O mesmo vale para um nome de módulo que não existe na suíte: o `unittest` falha, mas nada confere a lista recebida.
- **Impacto:** médio. Uma regressão (ou o gate de CI que usar o script) pode ser dada como verde sem ter rodado nada.
- **Sugestão:** capturar exceção em `run_module` e registrar o módulo como falho (código diferente de zero); conferir no fim que `len(results)` é igual ao número de módulos pedidos; rejeitar nomes que não estejam em `discover()`.
- **Relação com a tarefa:** nenhuma com o macOS; achado ao reexecutar os módulos que falharam na validação.
