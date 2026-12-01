# Referência da API

Base local: `http://127.0.0.1:8000`  
Documentação interativa: `http://127.0.0.1:8000/docs`

Todos os exemplos usam JSON. Os erros de validação retornam `422`.

## Autenticação

Todas as rotas de monitores exigem um header `Authorization: Bearer <access_token>`.
Sem o header, ou com um token inválido, expirado ou de outro tipo, a resposta é `401`.

### `POST /auth/register`

Registra um novo usuário.

Corpo:

```json
{
  "username": "lucas",
  "password": "minhasenha123"
}
```

Regras: username entre 3 e 50 caracteres. Senha com no mínimo 8 caracteres e no
máximo 72 bytes em UTF-8, que é o limite do bcrypt. Caracteres acentuados ocupam
2 bytes ou mais, então uma senha com acentos chega ao limite com menos de 72
caracteres. Fora dessas regras, a resposta é `422`.

Resposta `201`:

```json
{
  "id": 1,
  "username": "lucas",
  "is_active": true,
  "created_at": "2026-11-27T21:00:00"
}
```

Resposta `400`: username já existe.

---

### `POST /auth/login`

Autentica um usuário e retorna um par de tokens.

Corpo:

```json
{
  "username": "lucas",
  "password": "minhasenha123"
}
```

Resposta `200`:

```json
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 1800
}
```

O `access_token` expira em `ACCESS_TOKEN_EXPIRE_MINUTES` (padrão 30 min).  
O `refresh_token` expira em `REFRESH_TOKEN_EXPIRE_DAYS` (padrão 7 dias).

Resposta `401`: credenciais inválidas.

---

### `POST /auth/refresh`

Troca um refresh token válido por um novo par de tokens.

Regras da rotação:

- Cada refresh token tem um identificador único (`jti`) registrado na tabela
  `refresh_tokens` no momento em que é emitido (login ou refresh).
- Um refresh token só é aceito uma vez. Ao ser usado, ele é revogado e um novo
  refresh token é emitido no lugar.
- Se um refresh token já revogado for enviado de novo, a API entende que ele
  vazou: todos os refresh tokens ativos do usuário são revogados e é preciso
  fazer login novamente.
- Um access token enviado nesta rota é recusado, e um refresh token enviado como
  `Bearer` nas outras rotas também é recusado.

Corpo:

```json
{
  "refresh_token": "eyJ..."
}
```

Resposta `200`: mesmo formato do login.  
Resposta `401`: refresh token inválido, expirado, revogado, de outro tipo ou de
usuário inativo.

---

### `GET /auth/me`

Retorna os dados do usuário autenticado. Requer `Authorization: Bearer <access_token>`.

Resposta `200`:

```json
{
  "id": 1,
  "username": "lucas",
  "is_active": true,
  "created_at": "2026-11-27T21:00:00"
}
```

---

## Health

### `GET /health`

Confirma que a aplicação está respondendo.

Resposta `200`:

```json
{
  "status": "ok"
}
```

## Monitores

### `POST /monitors`

Cria um monitor.

Corpo:

```json
{
  "name": "API principal",
  "url": "https://example.com/health",
  "method": "GET",
  "interval_seconds": 60,
  "timeout_seconds": 5,
  "is_active": true,
  "expected_status_code": 200,
  "webhook_url": "https://hooks.example.com/notify"
}
```

Os campos `method`, `interval_seconds`, `timeout_seconds`, `is_active`,
`expected_status_code` e `webhook_url` possuem valores padrão ou são opcionais.
A URL e o `webhook_url` devem usar `http` ou `https`, sem usuário/senha embutidos.
Métodos aceitos: `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE` e `OPTIONS`.

Limites:

| Campo/recurso | Limite padrão |
| --- | --- |
| `interval_seconds` | mínimo 10 s |
| `timeout_seconds` | de 1 a 30 s |
| Monitores por usuário | 100 (`MAX_MONITORS_PER_USER`) |
| Redirecionamentos por check | 5 |

Antes de cada conexão e redirecionamento, a API resolve todos os IPs do DNS,
bloqueia qualquer endereço privado, loopback, link-local ou não público e fixa a
conexão TCP nos IPs validados. Essa fixação impede DNS rebinding entre a
validação e a conexão. O resultado do check usa `error_type="BLOCKED_TARGET"`
quando o destino viola essa política. O corpo da resposta não é baixado.

Quando configurado, o `webhook_url` recebe um `POST` sempre que uma verificação
detecta mudança de estado do monitor (de saudável para falho ou vice-versa).
Isso vale para as verificações automáticas do scheduler e para as manuais
(`POST /monitors/{monitor_id}/check`). Se a primeira verificação do monitor
falhar, o `monitor.down` é enviado imediatamente. Enquanto o estado não muda,
o alerta não se repete.

Regras de entrega:

| Resposta do webhook | Comportamento |
| --- | --- |
| `2xx` | Entregue. |
| `5xx`, `429`, timeout ou erro de rede | Nova tentativa, até 3 no total (espera de 1 s e depois 2 s). |
| Outros `4xx` | Recusado pelo destino, sem nova tentativa. |

Cada tentativa tem timeout de 5 segundos. Falhas no webhook são registradas em
log e nunca interrompem a verificação. O check e o evento são confirmados na
mesma transação antes da primeira tentativa de entrega. Eventos pendentes são
retomados pelo scheduler depois de reinício.

Cada POST inclui `X-HushMonitor-Event-ID`. O destino deve usar esse identificador
para idempotência: se a API cair depois de o destino aceitar o POST, mas antes
de salvar a confirmação, o mesmo evento pode ser reenviado. Payload enviado:

```json
{
  "event": "monitor.down",
  "monitor_id": 1,
  "monitor_name": "API principal",
  "url": "https://example.com/health",
  "checked_at": "2026-11-27T21:00:00+00:00",
  "status_code": null,
  "error_type": "TIMEOUT"
}
```

Eventos possíveis: `monitor.down` e `monitor.recovered`. O `checked_at` do
payload é enviado em UTC, com offset (`+00:00`).

Resposta `201`: o monitor criado, incluindo `id`, `created_at` e `updated_at`.  
Resposta `409`: o usuário atingiu `MAX_MONITORS_PER_USER` ou outra criação de
monitor para esse usuário está em andamento.

### `GET /monitors`

Lista os monitores do usuário autenticado em ordem crescente de ID.

Parâmetros de query:

| Parâmetro | Padrão | Limites | Descrição |
| --- | --- | --- | --- |
| `page` | `1` | mínimo `1` | Página solicitada. |
| `page_size` | `20` | de `1` a `100` | Itens por página. |

Exemplo: `GET /monitors?page=1&page_size=20`

Resposta `200`:

```json
{
  "items": [],
  "page": 1,
  "page_size": 20,
  "total": 0
}
```

### `GET /monitors/{monitor_id}`

Retorna um monitor pelo ID.

Resposta `200`: o monitor encontrado.  
Resposta `404`:

```json
{
  "detail": "Monitor not found"
}
```

### `PATCH /monitors/{monitor_id}`

Atualiza parcialmente um monitor. Envie somente os campos que devem mudar.

Corpo de exemplo:

```json
{
  "name": "API principal v2",
  "interval_seconds": 120,
  "is_active": false
}
```

Resposta `200`: o monitor atualizado.  
Resposta `404`: monitor não encontrado.

### `DELETE /monitors/{monitor_id}`

Remove um monitor e todo o seu histórico de verificações (`monitor_checks`).

Resposta `204`: sem corpo.  
Resposta `404`: monitor não encontrado.

## Verificações

### `POST /monitors/{monitor_id}/check`

Executa uma requisição HTTP usando as configurações do monitor e persiste o
resultado em `monitor_checks`. Se o resultado mudar o estado do monitor e houver
`webhook_url`, o webhook é enviado em background depois da resposta (veja as
regras em `POST /monitors`).

Resposta `200`:

```json
{
  "id": 1,
  "monitor_id": 1,
  "status_code": 200,
  "response_time_ms": 182.45,
  "success": true,
  "error_type": null,
  "error_message": null,
  "checked_at": "2026-10-30T20:00:00"
}
```

Em timeout, `status_code` é `null`, `success` é `false` e `error_type` é
`"TIMEOUT"`. Outras falhas de conexão usam `"REQUEST_ERROR"`; alvo de rede não
público usa `"BLOCKED_TARGET"`; excesso de redirecionamentos usa
`"TOO_MANY_REDIRECTS"`.

Resposta `404`: monitor não encontrado.  
Resposta `409`: já existe um check manual em execução para esse usuário.

### `GET /monitors/{monitor_id}/checks`

Retorna o histórico de verificações, da mais recente para a mais antiga. A
retenção padrão mantém 90 dias (`CHECK_RETENTION_DAYS`).

Parâmetros de query:

| Parâmetro | Padrão | Limites | Descrição |
| --- | --- | --- | --- |
| `page` | `1` | mínimo `1` | Página solicitada. |
| `page_size` | `20` | de `1` a `100` | Itens por página. |

Exemplo: `GET /monitors/1/checks?page=1&page_size=20`

Resposta `200`:

```json
{
  "items": [],
  "page": 1,
  "page_size": 20,
  "total": 0
}
```

Resposta `404`: monitor não encontrado.

### `GET /monitors/{monitor_id}/stats`

Calcula estatísticas a partir do histórico persistido. Como a retenção padrão
remove checks com mais de 90 dias, os números representam a janela ainda
armazenada (`CHECK_RETENTION_DAYS`).

Resposta `200`:

```json
{
  "monitor_id": 1,
  "total_checks": 3,
  "successful_checks": 2,
  "failed_checks": 1,
  "uptime_percentage": 66.67,
  "average_response_time_ms": 182.45
}
```

Para um monitor sem checks, o uptime é `0.0` e a latência média é `null`.
Resposta `404`: monitor não encontrado.

## Manutenção

O scheduler executa a limpeza de retenção a cada 24 horas, em lotes:

| Dados | Retenção padrão | Variável |
| --- | --- | --- |
| Checks | 90 dias | `CHECK_RETENTION_DAYS` |
| Refresh tokens expirados ou revogados | 30 dias após deixarem de ser úteis | `SECURITY_RECORD_RETENTION_DAYS` |
| Eventos de webhook entregues ou falhos | 30 dias | `WEBHOOK_EVENT_RETENTION_DAYS` |

`CLEANUP_BATCH_SIZE` define quantas linhas cada lote apaga, e
`CLEANUP_MAX_BATCHES` limita o trabalho por execução. Eventos pendentes ou em
processamento nunca são apagados pela retenção.

Uma lease no banco garante que apenas um processo execute os checks e apenas um
execute a retenção, mesmo com múltiplos workers. O scheduler renova sua lease
com heartbeat enquanto o ciclo estiver em andamento. A duração padrão é
`SCHEDULER_LEASE_SECONDS=600` (mínimo 60); após queda abrupta, outro processo
assume quando ela expirar.

Sempre que uma rota for criada, removida ou tiver seu contrato alterado,
atualize este arquivo na mesma alteração de código. Os testes em `tests/` devem
cobrir o novo comportamento antes do commit.
