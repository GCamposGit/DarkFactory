# SPEC

## Objetivo
Reduzir a varredura de 20 worktrees para menos de 10 minutos no Notebook, preservando a verificação ao vivo imediatamente antes de cada remoção e o bloqueio por arquivo aberto.

## Fora de escopo
- Alterar a cadência ou o subprocesso da varredura no despachante
- Relaxar verificações fail-closed, forçar remoções ou encerrar processos holders
- Reescrever a classificação inicial por snapshot, que já evita sondas desnecessárias

## Desenho
Manter o snapshot apenas na classificação e tornar a sonda final de cleanup seletiva e sempre nova: enumerar processos novamente, avaliar primeiro cwd, exe e cmdline normalizados contra a worktree e o checkout, reconhecer cwd dentro da worktree como holder imediato e chamar open_files somente para candidatos relacionados. Não considerar ancestrais genéricos do repositório como candidatos. Separar verificações somente leitura da sonda de processos para evitar re-sondas redundantes, conservando uma nova sonda imediatamente antes de cada operação destrutiva. Registrar duração, processos avaliados, candidatos e chamadas a open_files para medir a otimização.

## Arquivos a tocar
- core/git/ticket_workspace.py
- core/git/orphan_worktree_cleanup.py
- tests/test_ticket_workspace.py
- tests/test_cleanup_orphan_worktrees.py
- docs/manual/frota.md
- docs/FASE_ATUAL.md
- docs/evidence/USR-569-notebook-sweep.md
- .factory/learning_packs/USR-569.md

## Riscos
- Filtro excessivo pode deixar de reconhecer um holder; os critérios de candidatura devem cobrir cwd, exe e cmdline relacionados e falhar fechado quando a enumeração global for inconclusiva
- AccessDenied, término de processo e reutilização de PID no Windows não podem ser interpretados como holder inexistente fora da política já estabelecida
- Eliminar sondas redundantes não pode reutilizar resultado anterior entre operações destrutivas
- Medições de tempo podem variar com carga do Notebook; o relatório deve separar preparação das worktrees do tempo efetivo da varredura
