# Operação e segurança

## Checklist antes de produção

1. Gere `SECRET_KEY` aleatória; o valor de `.env.example` é recusado.
2. Aplique `alembic upgrade head` antes de iniciar a API.
3. Instale `requirements.lock` para reproduzir o conjunto auditado.
4. Faça backup do banco antes de migrations e antes de reduzir períodos de retenção.
5. Coloque a API atrás de HTTPS e rate limiting por IP, principalmente em:
   - `POST /auth/register`;
   - `POST /auth/login`;
   - `POST /auth/refresh`;
   - `POST /monitors/{id}/check`.
6. Restrinja a saída de rede no firewall como segunda camada contra SSRF. A
   aplicação valida e fixa DNS em IPs públicos, mas a política de egress também
   protege contra falhas futuras na camada de aplicação.
7. Monitore os eventos `scheduler_error`, `retention_cleanup_error`,
   `webhook_failed`, `webhook_blocked_target` e `outbox_delivery_error`.

## Scheduler em múltiplos processos

Todos os processos podem iniciar o APScheduler, mas uma lease em
`service_leases` elege somente um executor de checks. Um heartbeat renova a
lease durante todo o ciclo. A lease só funciona entre processos que usam o
mesmo banco.

Com SQLite, todos os workers precisam apontar para o mesmo arquivo no mesmo
host. Cópias locais do arquivo em réplicas diferentes não compartilham a lease e
executariam schedulers independentes. A duração padrão da lease é 600 segundos
(mínimo 60); se o processo eleito morrer sem liberar a lease, outro assume após
esse prazo.

## Webhook e idempotência

Check, estado atual e evento são gravados na mesma transação. O envio só começa
depois do commit. A outbox recupera eventos `pending` e eventos `processing`
cuja claim expirou.

A entrega é **pelo menos uma vez**, não exatamente uma vez. Se o destino aceitar
o POST e a API cair antes de salvar `delivered`, o evento poderá ser reenviado.
Cada chamada inclui `X-HushMonitor-Event-ID`; o consumidor deve persistir esse ID
e ignorar repetições.

## Retenção

A limpeza roda a cada 24 horas e apaga em lotes:

| Dados | Padrão |
| --- | --- |
| `monitor_checks` | 90 dias |
| `refresh_tokens` expirados/revogados | 30 dias após deixarem de ser úteis |
| `webhook_events` entregues/falhos | 30 dias |

Eventos pendentes/em processamento nunca são apagados. O estado atual fica em
`monitors.last_success`, portanto a remoção de checks antigos não reinicia a
detecção de transições.

Reduzir um período torna os dados antigos elegíveis para exclusão na próxima
execução. A exclusão é irreversível sem backup. `/checks` e `/stats` representam
somente a janela retida.

## SQLite

A aplicação habilita `PRAGMA foreign_keys=ON` em cada conexão. Ferramentas
externas que abrem o arquivo diretamente precisam habilitar o pragma por conta
própria; o SQLite deixa foreign keys desligadas por padrão para conexões novas.

Acompanhe o tamanho do arquivo e planeje backup/compactação conforme o volume.
A exclusão libera páginas para reutilização, mas não reduz automaticamente o
arquivo no disco. `VACUUM` exige janela de manutenção e espaço livre adicional;
não é executado automaticamente pela aplicação.

## Dependências

O conjunto exato está em `requirements.lock`. O checkup de 30/11/2026 executou
`pip-audit` sem vulnerabilidades conhecidas. Repita a auditoria ao atualizar o
lock:

```powershell
pip-audit -r requirements.lock
```
