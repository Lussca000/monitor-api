# Referência da API

Base local: `http://127.0.0.1:8000`  
Documentação interativa: `http://127.0.0.1:8000/docs`

Todos os exemplos usam JSON. Os erros de validação retornam `422`.

## Autenticação

Todas as rotas de monitores exigem um header `Authorization: Bearer <access_token>`.

### `POST /auth/register`

Registra um novo usuário.

Corpo:

```json
{
  "username": "lucas",
  "password": "minhasenha123"
}
```

Regras: username entre 3 e 50 caracteres, senha entre 8 e 128 caracteres.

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

Troca um refresh token válido por um novo par de tokens. O refresh token
anterior é descartado (rotação).

Corpo:

```json
{
  "refresh_token": "eyJ..."
}
```

Resposta `200`: mesmo formato do login.  
Resposta `401`: refresh token inválido ou expirado.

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
A URL e o `webhook_url` devem usar `http` ou `https`. Métodos aceitos: `GET`,
`HEAD`, `POST`, `PUT`, `PATCH`, `DELETE` e `OPTIONS`.

Quando configurado, o `webhook_url` recebe um `POST` sempre que o estado do
monitor muda (de saudável para falho ou vice-versa). Payload enviado:

```json
{
  "event": "monitor.down",
  "monitor_id": 1,
  "monitor_name": "API principal",
  "url": "https://example.com/health",
  "checked_at": "2026-11-27T21:00:00",
  "status_code": null,
  "error_type": "TIMEOUT"
}
```

Eventos possíveis: `monitor.down` e `monitor.recovered`.

Resposta `201`: o monitor criado, incluindo `id`, `created_at` e `updated_at`.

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

Remove um monitor.

Resposta `204`: sem corpo.  
Resposta `404`: monitor não encontrado.

## Verificações

### `POST /monitors/{monitor_id}/check`

Executa uma requisição HTTP usando as configurações do monitor e persiste o
resultado em `monitor_checks`.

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
`"TIMEOUT"`. Outras falhas de conexão usam `"REQUEST_ERROR"`.

Resposta `404`: monitor não encontrado.

### `GET /monitors/{monitor_id}/checks`

Retorna o histórico de verificações, da mais recente para a mais antiga.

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

Calcula estatísticas a partir do histórico persistido.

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

Sempre que uma rota for criada, removida ou tiver seu contrato alterado,
atualize este arquivo na mesma alteração de código. Os testes em `tests/` devem
cobrir o novo comportamento antes do commit.
