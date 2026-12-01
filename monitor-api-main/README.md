# HushMonitor

API REST para cadastrar e monitorar endpoints HTTP. Construída com FastAPI, SQLAlchemy e Alembic.

## Estado atual

O núcleo da aplicação está completo e funcional:

**Autenticação**
- Registro e login com senha bcrypt e tokens JWT
- Senha entre 8 caracteres e 72 bytes em UTF-8, que é o limite do bcrypt (acentos ocupam 2 bytes ou mais). Senhas acima do limite retornam `422` no registro e `401` no login
- Login retorna um access token (30 min) e um refresh token (7 dias)
- Endpoint `POST /auth/refresh` para renovar o access token sem novo login; o refresh token é rotacionado a cada uso
- Cada refresh token emitido é registrado na tabela `refresh_tokens` pelo seu `jti`. Na rotação, o token usado é revogado e deixa de funcionar
- Se um refresh token já revogado for reapresentado (sinal de roubo ou replay), todos os refresh tokens ativos do usuário são revogados e ele precisa fazer login de novo
- Access tokens e refresh tokens têm tipos distintos no payload JWT — um não pode ser usado no lugar do outro
- Todas as rotas de monitores exigem autenticação
- Usuários são completamente isolados entre si

**Monitores (CRUD)**
- Criar, listar (paginado), detalhar, atualizar parcialmente e excluir monitores
- Cada monitor tem URL, método HTTP, intervalo de verificação, timeout, status code esperado e webhook opcional
- `updated_at` atualizado automaticamente em toda alteração via `PATCH`
- Excluir um monitor remove também todo o seu histórico de verificações (`monitor_checks`)

**Verificações**
- Verificação manual via `POST /monitors/{id}/check`
- Verificações automáticas em background — o scheduler verifica todos os monitores ativos respeitando o `interval_seconds` de cada um, executando os checks em paralelo via `ThreadPoolExecutor`
- Uma lease compartilhada no banco elege um único scheduler entre múltiplos workers/processos. Um heartbeat renova a lease durante todo o ciclo; se o processo eleito cair, outro assume quando a lease expirar
- Todas as comparações de horário do scheduler são feitas em UTC, então o intervalo é respeitado independentemente do fuso horário da máquina
- Cada ciclo do scheduler (a cada 1 s) busca todos os monitores ativos junto com o último check de cada um em uma única query, usando o índice `(monitor_id, checked_at)` de `monitor_checks`
- `GET /monitors/{id}/stats` é calculado com agregação no banco (`COUNT`, `SUM`, `AVG`), sem carregar o histórico na memória
- Histórico paginado de verificações com `GET /monitors/{id}/checks`
- Estatísticas de uptime e latência média com `GET /monitors/{id}/stats`

**Alertas via webhook**
- Cada monitor pode ter um `webhook_url` opcional
- O sistema dispara um `POST` para esse endpoint sempre que uma verificação detecta mudança de estado, seja ela automática (scheduler) ou manual (`POST /monitors/{id}/check`): de saudável para falho (`monitor.down`) ou de falho para saudável (`monitor.recovered`)
- Se a primeira verificação de um monitor já falhar, `monitor.down` é enviado na hora. Enquanto o estado não muda, nenhum alerta é repetido
- Na verificação manual, o webhook é enviado em background, depois da resposta, então a rota não espera a entrega
- Só respostas `2xx` contam como entregues. Timeout, erro de rede, `5xx` e `429` são tentados até 3 vezes (espera de 1 s e depois 2 s). Outros `4xx` não são repetidos
- Cada tentativa é logada (`webhook_delivered`, `webhook_rejected`, `webhook_timeout`, `webhook_error`), e a desistência final gera `webhook_failed`
- O check e o evento de alerta são persistidos juntos em uma outbox transacional (`webhook_events`); nenhum webhook é enviado antes do commit do check
- Transições usam controle otimista por versão no monitor, impedindo que checks concorrentes emitam o mesmo `monitor.down`/`monitor.recovered`
- Eventos pendentes sobrevivem a reinício. O header `X-HushMonitor-Event-ID` permite que o destino elimine uma possível duplicata caso a API caia depois de o destino aceitar o POST, mas antes de registrar a entrega

**Segurança e limites**
- URLs de monitor e webhook aceitam somente HTTP/HTTPS, sem credenciais embutidas. Antes de cada conexão e redirecionamento, todos os IPs do DNS são validados; a conexão TCP é fixada nesses IPs públicos, impedindo troca de DNS entre validação e conexão (DNS rebinding). Endereços privados, loopback, link-local ou não públicos são bloqueados (`BLOCKED_TARGET`)
- O checker segue no máximo 5 redirecionamentos e fecha a resposta sem baixar o corpo, pois só usa status e headers
- Intervalo mínimo de 10 segundos, timeout de 1 a 30 segundos e até `MAX_MONITORS_PER_USER` monitores por usuário (padrão 100). A criação é serializada por usuário para o limite também valer sob concorrência
- Apenas um check manual por usuário pode ficar em execução; outra tentativa simultânea recebe `409`
- Em exposição pública, use rate limiting no proxy/API gateway para registro, login e chamadas manuais. A aplicação limita concorrência e custo por chamada, mas não substitui limitação por IP na borda
- URLs registradas em log são reduzidas a esquema, host e porta; caminho, query string e credenciais nunca entram no log
- SQLite usa `PRAGMA foreign_keys=ON` em todas as conexões da aplicação
- A aplicação recusa a chave de exemplo, chaves com menos de 32 caracteres e algoritmo JWT diferente de HS256

**Retenção**
- Uma rotina diária apaga dados antigos em lotes: checks (90 dias), refresh tokens expirados/revogados (30 dias após deixarem de ser úteis) e eventos de webhook concluídos (30 dias)
- Os períodos, tamanho do lote e número máximo de lotes são configuráveis por variáveis de ambiente
- O estado atual do monitor fica em `monitors.last_success`; apagar o histórico antigo não provoca um novo alerta falso
- `/checks` e `/stats` refletem somente o histórico ainda retido

**Infraestrutura**
- Logging estruturado em JSON (arquivo `logs/app.log` + console), com os campos `timestamp`, `level`, `logger` e `message`, além dos campos extras de cada evento
- Request ID único (UUID) por requisição, retornado no header `X-Request-ID`
- Suíte automatizada cobrindo auth, CRUD, isolamento, SSRF, foreign keys, concorrência de transições, outbox, eleição do scheduler, retenção, paginação, stats e webhooks

## Tecnologias

- Python 3.14 (versão usada nos testes)
- FastAPI
- Pydantic v2 + pydantic-settings
- SQLAlchemy 2.x
- Alembic
- SQLite
- APScheduler 3.x
- PyJWT (JWT HS256) + bcrypt (hash de senha, usado direto, sem passlib)
- httpx
- python-json-logger
- pytest

## Estrutura

```text
app/
  core/
    config.py          # configurações via variáveis de ambiente
    security.py        # dependência JWT (get_current_user)
    network_security.py # política SSRF e sanitização de URLs para logs
    logging.py         # setup de logging estruturado
  db/
    database.py        # engine, sessão e dependência get_db
    models.py          # User, RefreshToken, Monitor, MonitorCheck, WebhookEvent, ServiceLease
  routers/
    auth.py            # rotas /auth/*
    monitors.py        # rotas /monitors/*
  schemas/
    auth.py            # contratos de entrada/saída de autenticação
    monitor.py         # contratos de entrada/saída de monitores
  services/
    auth.py            # hashing de senha, criação de JWT, rotação de refresh token, CRUD de usuário
    checker.py         # check HTTP com proteção SSRF e resposta sem download do corpo
    check_persistence.py # persistência atômica do check, estado e evento
    scheduler.py       # loop automático e eleição por lease no banco
    alerting.py        # payload e entrega HTTP de webhooks
    outbox.py          # claim, recuperação e entrega da outbox
    leases.py          # leases compartilhadas entre processos
    retention.py       # limpeza periódica em lotes
  middleware/
    logging.py         # middleware de rastreamento por request
alembic/               # migrations
tests/                 # suíte de testes
main.py                # ponto de entrada da aplicação
```

Consulte a referência de endpoints em [docs/api.md](docs/api.md) e o guia de
produção, segurança, backup e retenção em [docs/operations.md](docs/operations.md).

## Configuração local

Crie e ative o ambiente virtual:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Para reproduzir exatamente o ambiente validado:

```powershell
pip install -r requirements.lock
```

Para desenvolvimento, aceitando atualizações compatíveis dentro das versões testadas
(exceto `httpx`, fixado porque o transporte DNS-pinned usa integração com `httpcore`):

```powershell
pip install -r requirements.txt
```

As versões no `requirements.txt` usam `~=`. O `requirements.lock` fixa também as
dependências transitivas. O `httpx2` aparece instalado porque o
`fastapi[standard]` depende dele; o código do projeto usa apenas o `httpx`.

Se você está atualizando um ambiente antigo, remova os pacotes que saíram do projeto:

```powershell
pip uninstall passlib python-jose ecdsa
```

Copie `.env.example`, mas substitua obrigatoriamente `SECRET_KEY`: o valor de
exemplo é recusado no startup. Uma forma de gerar uma chave é:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Configuração:

```env
DATABASE_URL=sqlite:///./monitor.db
SCHEDULER_ENABLED=true
SCHEDULER_MAX_WORKERS=10
SECRET_KEY=gere-uma-chave-aleatoria-com-pelo-menos-32-caracteres
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=30
REFRESH_TOKEN_EXPIRE_DAYS=7
MAX_MONITORS_PER_USER=100
CHECK_RETENTION_DAYS=90
SECURITY_RECORD_RETENTION_DAYS=30
WEBHOOK_EVENT_RETENTION_DAYS=30
CLEANUP_BATCH_SIZE=5000
CLEANUP_MAX_BATCHES=100
SCHEDULER_LEASE_SECONDS=600
```

## Banco de dados e migrations

Aplicar todas as migrations:

```powershell
.\.venv\Scripts\alembic.exe upgrade head
```

Ver a migration atualmente aplicada:

```powershell
.\.venv\Scripts\alembic.exe current
```

Criar uma nova migration após alterar os modelos:

```powershell
.\.venv\Scripts\alembic.exe revision --autogenerate -m "descricao da alteracao"
```

Revise sempre a migration gerada antes de aplicar `upgrade head`.

Migrations existentes, em ordem:

| Revisão | O que faz |
| --- | --- |
| `1_create_users_table` | Cria a tabela `users`. |
| `2_create_monitors_and_checks_tables` | Cria `monitors` e `monitor_checks`. |
| `2170cd498b76` | Adiciona `webhook_url` em `monitors`. |
| `3a1f0c9e7b42` | Remove checks órfãos e recria a FK `monitor_checks.monitor_id` com `ON DELETE CASCADE`. |
| `4b7d2e1f9a63` | Cria a tabela `refresh_tokens`. Refresh tokens emitidos antes dela deixam de ser aceitos, e os usuários precisam fazer login de novo. |
| `5c8e3a2d1b74` | Troca o índice `monitor_checks(monitor_id)` pelo índice composto `monitor_checks(monitor_id, checked_at)`. |
| `6d9f4b3e2c85` | Adiciona estado atômico do monitor, outbox de webhooks, leases compartilhadas, índices de retenção, cascata de usuário e ajusta valores antigos para intervalo mínimo de 10 s e timeout máximo de 30 s. |

## Executar a API

```powershell
.\.venv\Scripts\fastapi.exe dev main.py
```

Depois, acesse:

- Documentação interativa: `http://127.0.0.1:8000/docs`
- Health check: `http://127.0.0.1:8000/health`

## Testes

```powershell
.\.venv\Scripts\pytest.exe
```

Os testes usam um SQLite temporário (um arquivo novo por teste, criado em uma pasta temporária do pytest) e não alteram o arquivo `monitor.db`.

Mesmo para rodar os testes, `DATABASE_URL` e `SECRET_KEY` precisam estar definidas (no `.env` ou como variáveis de ambiente), porque a configuração é validada na importação da aplicação.
