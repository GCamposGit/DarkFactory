# Runbook: Distributed Fleet Workers (USR-286 / USR-277)

## 1. Visão Geral e Topologia da Frota

A frota da Dark Factory opera com capacidade para até **3 ciclos simultâneos**, distribuídos em 3 máquinas físicas/virtuais:

| Host ID | Máquina | Sistema Operacional | Prioridade | Capacidade (MaxSlots) | Papel Típico |
|---|---|---|---|---|---|
| `notebook` | AI_Notebook | Windows 11 | 1 (Primary) | 1 | Máquina de desenvolvimento e orquestração local |
| `grokbox` | Grokbox VM | Linux (Ubuntu) | 2 (Secondary) | 1 | Runner de alta velocidade (testes em ~2-4 min), tentado quando está no ar |
| `desktop` | DESKTOP-G45IPEM | Windows 10/11 | 3 (Fallback) | 1 | Test worker Windows, Docker, GPU local |

### Princípios Operacionais Inegociáveis
1. **1 ciclo por host**: Cada máquina executa estritamente uma demanda completa por vez (preparação, desenvolvimento, validação, revisão, integração e release).
2. **Prioridade não bloqueante**: Se o Notebook estiver livre, recebe a próxima demanda; se estiver ocupado ou em drain, o Grokbox é admitido sem espera; se ambos ocupados, o Desktop é admitido.
3. **Desacoplamento de Harness**: Máquina e Harness são decisões distintas. Não fixar Grok no Grokbox ou Codex no Notebook. A escolha de harness por estágio segue `core.line.routing.pick('development')` com piso de cota de 15.0%.
4. **Isolamento de Worktrees**: Cada demanda roda em sua própria worktree isolada (`.worktrees/usr-XXX`).
5. **Autonomia Git, Deploy e Backup (USR-57)**: Nunca solicitar comandos Git manuais (`commit`, `push`, `merge`), deploys ou rotinas de backup ao Owner.

---

## 2. Inventário e Verificação (Probe)

Para inspecionar a prontidão de um host, ferramentas de compilação, harnesses e conexão ao banco Postgres:

```bash
python scripts/start_fleet_worker.py probe --host grokbox --json
```

No PowerShell (Windows):
```powershell
python scripts/start_fleet_worker.py probe --host notebook
python scripts/start_fleet_worker.py probe --host desktop
```

O probe verifica:
- Ferramentas no `PATH`: `git`, `gh`, `node`, `python`.
- Harnesses disponíveis: `claude`, `codex`, `grok`, `antigravity`.
- Conectividade com o banco Postgres de controle via Tailscale (`DARKFAC_HF02_DATABASE_URL`).
- Acessibilidade dos caminhos dos projetos registrados em `.factory/projects.json`.

---

## 3. Execucao, drain e rollback

O daemon por host (`start`, `status`, `drain`, `stop`, `rollback` de `scripts/start_fleet_worker.py` e o
`start_onprem_worker.ps1`) era o worker da esteira da nuvem e foi aposentado: `start_fleet_worker.py` agora so
tem o `probe`. A execucao da frota e o despachante (`core/line/fleet_dispatcher.py`, tarefa agendada
`DarkFac-Fleet-Dispatcher`) mais `python C:\dev\DarkFac\run_ticket.py <TICKET_ID>`; as reservas de host
sao feitas pelo `LineLock` (um ciclo por host). Para pausar um host, pare a tarefa do despachante nele e deixe
o ciclo em andamento terminar; para retomar, inicie a tarefa. Worktrees e evidencias sao preservados.

---

## 7. Tratamento de Acesso Exclusivo do Owner (Owner Actions)

Se durante o inventário ou operação for detectada uma falha de autenticação exclusiva que exija ação humana (ex.: expiração de token do GitHub, reautenticação de harness via navegador ou ajuste de chave de API):

1. **É proibido** pedir ao owner que execute comandos manuais de Git, deploy ou rotinas de backup.
2. O agente deve registrar imediatamente uma **Owner Action estruturada** no arquivo `.factory/owner_actions/owner_actions.json`.
3. A OA deve conter:
   - Identificador único (`OA-XXX`).
   - Título claro e objetivo.
   - Passo a passo detalhado, tela por tela, na interface do provedor.
   - Critério de verificação executável (`verification_command`).
   - Tickets que ficam bloqueados aguardando a ação.
