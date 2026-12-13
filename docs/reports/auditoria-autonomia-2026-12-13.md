# Auditoria de autonomia da DarkFac

## Onde a operação parou

Em 13/12/2026 às 06h11 de Brasília o despachante atualizava o estado e o notebook estava livre. A fila tinha seis tickets planejados. O indicador registrava zero ciclos bloqueados.

| Ticket | Evidência observada | Decisão no ensaio |
| --- | --- | --- |
| USR-446 | Revisão bloqueada desde 21/11 | Elegível |
| USR-582 e USR-584 | Revisão bloqueada desde 27/11 | Elegíveis |
| USR-449 | Divergência de evidência de build desde 05/12 | Elegível para nova verificação |
| USR-450 | Depende de USR-446 | Aguardar |
| USR-451 | Depende de USR-449 e USR-450 | Aguardar |

O ensaio usou a fila canônica combinada com o histórico Git e uma cópia SQLite do banco de admissão. Seleção não comprova execução. Em USR-449 o vínculo salvo aponta para um commit diferente do HEAD da worktree. Uma retomada pode voltar a recusar esse candidato. A aprovação de outra árvore não prova a integridade da atual.

## Arquitetura e reparos

1. **Entrada.** O registro operacional e o histórico Git podem discordar. O despachante combina os dois e preserva encerramentos do histórico. Limitei a espera pela atualização Git a 30 segundos. Se ela falhar, a leitura usa a referência local e consulta a fila operacional.
2. **Admissão.** O SQLite mantinha suspensões sem prazo, inclusive depois que a política passou a dispensar revisão. A própria admissão agora calcula a próxima tentativa de falhas técnicas conhecidas. Cada nova falha cobra o orçamento uma vez por execução. Consultar a fila preserva a evidência. O prazo cresce até um dia. Causas desconhecidas e decisões reservadas ao owner continuam bloqueadas.
3. **Execução.** Uma exceção na consulta de capacidade de uma máquina agora deixa as demais prosseguirem. A reserva continua obrigatória. Uma entrega pendente em revisão pode retomar depois da espera técnica.
4. **Verificação.** Quando a revisão é obrigatória, o limite conta correções. A última correção também passa pelo revisor. Um parecer esgotado pode orientar uma correção na retomada. A validação e a aprovação continuam vinculadas ao candidato.
5. **Operação.** Dependências abertas entram na contagem de ciclos bloqueados. Alertas de falha técnica conhecida e de fila bloqueada vão ao DarkHub. Decisões humanas mantêm o canal dedicado.

## Isolamento e validação

Uma pasta temporária dentro do checkout herdou o Git do diretório pai. O gerenciador de commits agora confirma a raiz do repositório antes de tocar no índice. O teste verifica que uma pasta sem checkout não altera o HEAD nem o índice do pai.

Passaram 333 testes focados e mais três de isolamento, commit e entrega bloqueada. No conjunto ampliado de 420 casos, antes do último ajuste, passaram 381. Houve 35 falhas de preparação por clone Git, dois erros de push em repositórios de teste, uma fixture indisponível e uma falha de entrega bloqueada. Esta última foi corrigida e passou no reteste. Não houve uma execução completa verde. O despachante em operação ainda informava o SHA anterior à intervenção.

## Segunda intervenção

O despachante e a leitura de demandas agora usam a mesma regra para resolver divergências entre histórico e fila. O banco de admissão contém as continuações e fornece uma visão operacional com etapa, candidato, worktree, causa e prazos. Arquivos antigos são importados e a projeção pode ser restaurada depois de uma interrupção. Uma continuação impede que a seleção abra outro build, inclusive quando o despachante retomou outro ticket antes de consultar o restante da fila.

O arquivo local de agendamento do snapshot não entra no controle de versão. Antes, ele aparecia como mudança de produto e podia impedir a sincronização do notebook. Os testes de Git e revisão foram exercitados em cópia descartável com origens Git locais. A seleção de fixture e os identificadores usados no teste de privacidade foram estabilizados.

## Limites da mudança

O registro de negócio continua no control store e os artefatos de validação ficam na worktree. Uma leitura da visão operacional não substitui prova de merge, deploy ou integridade do candidato. A compatibilidade com o histórico Git continua necessária para tickets antigos.

O critério operacional é observar um projeto real entrar, sobreviver a uma interrupção, retomar o mesmo candidato e produzir evidência de integração e funcionamento em produção. O ensaio local cobre seleção e recuperação. A operação contínua e a entrega de ponta a ponta permanecem sem comprovação.
