# Runbook — HF-27-09: Topologia VPS + on-prem

Este runbook cobre os pre-requisitos humanos (dashboards, portais, arquivos de
ambiente) para colocar em pe a topologia da frota (tailnet + Postgres) descrita em
`docs/handoffs/production-line/HF-27-09.md` e
`docs/PRODUCTION_LINE_PLAN_2026-09-22.md` (secao 7). A fabrica automatiza tudo
o que da para automatizar (detectar, sondar, gerar comando, verificar); os
itens abaixo exigem um clique humano em uma UI de terceiros.

Todos os passos assumem a versao atual das interfaces em 2026-09. Se um rotulo
de tela nao bater exatamente com o que voce ve, procure o campo mais parecido
pelo nome ou posicao descritos e continue — a estrutura geral (Settings /
Environment / Keys) tende a ser estavel entre versoes.

## Indice

1. Tailscale: chaves de auth para VPS e hosts on-prem
2. Postgres: bind exclusivo na interface Tailscale
3. O que a VPS roda hoje (esteira da nuvem aposentada)
4. Verificacao final

---

## 1. Tailscale — gerar auth keys

Precisamos de uma tailnet unindo: VPS (Hetzner CX23), Desktop, Notebook, e o
Postgres (rodando na VPS ou em outro host da tailnet).

1. Acesse `https://login.tailscale.com/admin/machines` e faca login com a
   conta dona da tailnet da fabrica.
2. No menu lateral esquerdo, clique em **Settings**.
3. Clique na aba **Keys**.
4. Clique no botao **Generate auth key...** (canto superior direito).
5. Na caixa de dialogo "Generate auth key", preencha:
   - **Description**: `darkfac-vps-worker` (para a chave da VPS) ou
     `darkfac-onprem-<nome-da-maquina>` para cada host on-prem.
   - **Reusable**: marque OFF (chave de uso unico) a menos que va reinstalar o
     mesmo host varias vezes; nesse caso marque ON.
   - **Ephemeral**: deixe OFF (queremos que o host permaneca registrado na
     tailnet mesmo se ficar offline por um tempo).
   - **Tags**: se sua tailnet usa ACL tags, adicione `tag:darkfac-worker` (ou
     deixe em branco se voce nao configurou tags ainda).
   - **Expiration**: escolha `90 days` (o padrao) e coloque um lembrete para
     renovar; ou `Never expire` se preferir nao repetir este passo (menos
     seguro).
6. Clique em **Generate key**. Copie o valor exibido (comeca com `tskey-auth-`)
   — ele so aparece uma vez.
7. Repita os passos 4-6 para cada host que precisa entrar na tailnet: VPS,
   Desktop, Notebook (uma chave por host, ou uma reusable se preferir).
8. Em cada host, instale o Tailscale (se ainda nao instalado) e rode:
   - VPS (dentro do container ou no host, conforme onde o Postgres/worker
     rodar): `tailscale up --authkey=<chave-gerada> --hostname=darkfac-vps`
   - Desktop: `tailscale up --authkey=<chave-gerada> --hostname=darkfac-desktop`
   - Notebook: `tailscale up --authkey=<chave-gerada> --hostname=darkfac-notebook`
9. Confirme que os tres hosts aparecem em
   `https://login.tailscale.com/admin/machines` com status "Connected", e
   anote o IP `100.x.y.z` de cada um (voce vai precisar do IP da VPS/Postgres
   no passo 3).

## 2. Postgres — bind exclusivo na interface Tailscale

Objetivo: o Postgres so aceita conexoes vindas da tailnet, nunca da internet
publica.

Situacao de producao: o Postgres e um servico de banco **separado** no Dokploy
(host interno `darkfaccore-postgresprimary-aebh67:5432`, rede externa
`dokploy-network`). Ele nao publica porta nenhuma no host (nao responde em
`100.83.176.60:5432`), entao os workers on-prem nao o alcancam. **Nao mexa no
servico do banco.** Em vez disso o compose `darkfac-cloud`
(`deploy/dokploy/docker-compose.cloud.yml`) inclui o servico
`darkfac-pg-tailnet`: um encaminhador TCP minimo (`alpine/socat`, versao
fixada) que entra na `dokploy-network`, onde o hostname interno do banco
resolve, e publica a porta **somente no IP Tailscale da VPS**:

```yaml
ports:
  - "${DARKFAC_TAILNET_BIND_IP:-100.83.176.60}:5432:5432"
```

Propriedades:

- Nunca publica em `0.0.0.0` (coberto por
  `tests/test_cloud_compose_line_autonomy.py`). Para trocar o IP (ex.: a VPS
  ganhou outro IP Tailscale), defina `DARKFAC_TAILNET_BIND_IP` no ambiente do
  compose no Dokploy. Para apontar para outro upstream, defina
  `DARKFAC_PG_UPSTREAM=host:porta`.
- Isolamento de falha: nenhum outro servico depende dele e ele nao tem
  healthcheck. Se o bind falhar (Tailscale fora do ar, IP ausente no host), so
  o container `darkfac-pg-tailnet` fica em restart-loop;
  backup-cron nao e afetado.
- Seguranca: a autenticacao continua sendo a do proprio Postgres (usuario e
  senha); o filtro de rede e a tailnet (ACL do Tailscale). Nao ha TLS no
  encaminhador; o trafego trafega dentro do tunel WireGuard do Tailscale.

Passos (uma vez):

1. No Dokploy, abra o compose `darkfac-cloud` > **Deploy** para subir o novo
   servico (o Dokploy so o cria quando o compose e reimplantado). Confirme na
   aba **Logs** de `darkfac-pg-tailnet` a linha `listening on ... port 5432`.
   Se aparecer `cannot assign requested address`, o IP de `DARKFAC_TAILNET_BIND_IP`
   nao existe no host: confira `tailscale ip -4` na VPS.
2. Do Desktop (ja na tailnet), teste:
   `psql "postgresql://<user>:<senha>@100.83.176.60:5432/<database>" -c "select 1;"`.
   Deve conectar. De uma rede fora da tailnet, a mesma tentativa deve dar
   timeout/connection refused.
3. Anote a URL final, ja no formato Tailscale, para usar nos passos 3 e 6:
   `postgresql://<user>:<senha>@100.83.176.60:5432/<database>` (mesmo usuario,
   senha e banco que o worker da VPS ja usa em `DARKFAC_HF02_DATABASE_URL`; so o
   host muda de `darkfaccore-postgresprimary-aebh67` para o IP Tailscale).

Alternativa (Postgres nativo, fora do Dokploy): edite `postgresql.conf`,
`listen_addresses = 'localhost,100.x.y.z'`, e em `pg_hba.conf` permita apenas
`100.64.0.0/10` (faixa CGNAT do Tailscale).

## 3. O que a VPS roda hoje

A esteira de execucao da nuvem (coordenador, worker com Claude Code/Codex, canario e workers on-prem
`start_onprem_worker.ps1`) foi aposentada. Os tickets rodam na frota (`run_ticket.py` + despachante), e
o login dos harnesses (Claude Code, Codex) e feito em cada host da frota, nao na VPS.

Servicos que ficam no compose `darkfac-cloud` (`deploy/dokploy/docker-compose.cloud.yml`):

- `darkfac-backup-cron`: backup de 3 camadas e guarda de disco (sem healthcheck).
- `darkfac-pg-tailnet`: o forwarder da secao 2.

O Hub (compose proprio) segue como esta. As variaveis do compose estao em
`deploy/dokploy/env.cloud.example`; os segredos ficam no cofre do Dokploy.

## 4. Verificacao final

- [ ] `python C:\dev\DarkFac\scripts\dokploy_redeploy.py` termina verde: o container `darkfac-backup-cron`
      roda na imagem exata do candidato.
- [ ] Os hosts da frota alcancam o Postgres pela tailnet (secao 2) e
      `python scripts/start_fleet_worker.py probe --host <host>` mostra `Database Connected: True`.
