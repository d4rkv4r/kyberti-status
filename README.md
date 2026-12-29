# kyberti-status

Monitor de disponibilidade **externo** à VM de produção (Oracle Cloud). Se a VM cair, este monitor continua rodando
no GitHub e avisa.

- `.github/workflows/uptime.yml`: a cada 5 min (o GitHub pode atrasar agendamentos alguns minutos) roda `check.py`.
- Checa `app.kyberti.com/api/healthz`, `app.kyberti.com/`, `kyberti.com/`, `kybercare.com.br/`,
  `app.kybercare.com.br/healthz`, `app.kybercare.com.br/api/health` e `agendar.kybercare.com.br/healthz`.
- Lê o status que a VM publica a cada 15 min (`infra/deploy/status/publish.sh` → OCI Object Storage, pre-authenticated
  request só leitura de um único objeto; URL no segredo `STATUS_URL`): alerta se o status parar de atualizar
  (> 50 min), se o backup diário falhou ou não concluiu nas últimas 27 h, ou se o disco passar de 85 %.
- Só alerta quando a mesma checagem falha **duas vezes seguidas** (de novo 60 s depois).
- Alerta = **uma issue** com o rótulo `alerta` (o GitHub manda e-mail ao dono do repositório). Se o conjunto de falhas
  muda, comenta; quando tudo volta, comenta e fecha a issue.

O repositório é **público** de propósito: Actions é gratuito e sem limite de minutos em repositório público (num
privado, 5 em 5 min gastaria ~8.600 min/mês, acima dos 2.000 gratuitos). Nada aqui é segredo: só URLs públicas.
Os logs das execuções e as issues ficam públicos (mostram só se algo caiu e percentuais de disco/memória).

## Configuração (uma vez)

```bash
cd ~/PROJETOS/kyberti-status
gh repo create d4rkv4r/kyberti-status --public --source . --push
(cd ~/PROJETOS/infra && ./tf output -raw status_url) | gh secret set STATUS_URL -R d4rkv4r/kyberti-status
gh workflow run uptime.yml -R d4rkv4r/kyberti-status           # 1ª execução: deve terminar "tudo ok"
```

Confirme em github.com → *Settings › Notifications* que "Watching" manda e-mail (padrão) e que o repositório está
como *Watching* (o dono já fica, por padrão).

## Testar o alerta

```bash
gh workflow run uptime.yml -R d4rkv4r/kyberti-status -f simular_url=https://app.kyberti.com/api/nao-existe-teste
# ~2 min depois: issue "[alerta] Produção com falha" aberta + e-mail
gh workflow run uptime.yml -R d4rkv4r/kyberti-status                # sem a simulação: comenta e fecha a issue
```

Teste local, sem GitHub (o estado fica num arquivo em vez de issue):

```bash
STATUS_URL=$(cd ~/PROJETOS/infra && ./tf output -raw status_url) STATE_FILE=/tmp/uptime.json \
  SIMULATE_URL=https://app.kyberti.com/api/nao-existe-teste RETRY_SECONDS=5 python3 check.py
```

## Manutenção

- O GitHub desliga workflows agendados de repositório público após 60 dias sem atividade; o próprio workflow chama
  a API de "enable" a cada execução para manter o agendamento ativo.
- O pre-authenticated request do status vence em 31/12/2028 (`infra/terraform/backup.tf`); ao renovar, atualize o
  segredo `STATUS_URL`.
- Nova URL para monitorar: acrescente em `CHECKS` no `check.py`.
