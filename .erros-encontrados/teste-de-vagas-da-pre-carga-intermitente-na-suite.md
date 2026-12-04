# Teste das vagas da pré-carga falha de forma intermitente na suíte completa

- **Data:** 2026-12-03
- **Local:** `tests/test_ui_review.py`, `PreloadBudgetTests.test_a_window_takes_the_first_background_slot_and_proxies_fill_the_rest_without_filling_the_session` (asserção da linha 5552).
- **Descrição:** na execução completa de `tests.test_ui_review` no macOS (220 testes, cerca de 18 minutos), o teste falhou com `2 != 1 : com uma janela pendente o proxy só ocupa a vaga que sobra`: quando a espera `wait_until` termina, já há dois proxies em vez de um. Rodado isolado, passou 4 de 4 vezes. O mais provável é uma questão de tempo: a janela (FFmpeg com `throttled_ffmpeg("0.5")`) termina, ou libera a vaga, antes da asserção numa máquina carregada, e um segundo proxy entra de forma legítima. O próprio teste já cita uma corrida parecida com o áudio contínuo, contornada desligando o áudio.
- **Impacto:** baixo. A suíte acusa falha sem defeito do produto confirmado; não verifiquei se a política de vagas falha de fato sob carga.
- **Sugestão:** conferir as vagas pelo estado do gerenciador (`slot_kinds(session)` com a janela ainda em curso) em vez de contar comandos depois da espera, ou manter a janela presa (um FFmpeg falso que só termina quando o teste libera) até as asserções.
- **Relação com a tarefa:** apareceu ao validar a correção da revisão ao trocar de plano (mudança só em JavaScript, que este teste do servidor não executa); não foi alterado.
