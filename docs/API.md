```markdown
# infra-proxy API Documentation

## Base URL
```

http://localhost:8001/api/v1

````

## Authentication

В текущей версии аутентификация не требуется. В будущем планируется JWT или mTLS.

## Endpoints

### Containers

#### POST /containers/build

Пересобирает контейнер через `docker compose build`.

**Request:**
```json
{
  "container": "frontend"
}
````

**Response:**

```json
{
  "success": true,
  "container": "frontend",
  "logs": "Build complete...",
  "duration_ms": 1234.5
}
```

**Errors:**

- 403 — операция не разрешена или контейнер не в стеке
- 404 — контейнер не найден
- 500 — ошибка Docker

#### POST /containers/restart

Перезапускает контейнер.

**Request:**

```json
{
  "container": "backend"
}
```

**Response:**

```json
{
  "success": true,
  "container": "backend",
  "duration_ms": 500.0
}
```

#### GET /containers/{container}/logs

Возвращает логи контейнера.

**Query Parameters:**

- `tail` (int, default: 100) — количество строк
- `since` (string, optional) — ISO timestamp

**Response:**

```json
{
  "container": "backend",
  "logs": "2026-12-02T10:00:00Z INFO Starting...",
  "tail_lines": 100
}
```

#### POST /containers/exec

Выполняет команду внутри контейнера.

**Request:**

```json
{
  "container": "backend",
  "command": "ls -la"
}
```

или

```json
{
  "container": "backend",
  "command": ["ls", "-la"]
}
```

**Response:**

```json
{
  "container": "backend",
  "command": "ls -la",
  "exit_code": 0,
  "stdout": "total 32\ndrwxr-xr-x 1 root root 4096 ...",
  "stderr": "",
  "duration_ms": 150.0
}
```

#### DELETE /containers/{container}?confirm=true

Удаляет контейнер. **Требует подтверждения** через query parameter.

**Response:**

```json
{
  "status": "removed",
  "container": "backend"
}
```

**Errors:**

- 400 — не передан `confirm=true`
- 403 — контейнер не в стеке
- 404 — контейнер не найден

#### GET /containers/

Возвращает список контейнеров из разрешённого стека.

**Response:**

```json
[
  {
    "name": "backend",
    "status": "running",
    "image": "myapp-backend:latest",
    "created": "2026-12-01T10:00:00Z"
  }
]
```

### Audit

#### GET /audit/events

Возвращает события аудита.

**Query Parameters:**

- `since` (datetime, optional)
- `event_type` (string, optional)
- `operation` (string, optional)
- `container` (string, optional)
- `status` (string, optional)
- `limit` (int, default: 100)
- `offset` (int, default: 0)

**Response:**

```json
{
  "events": [
    {
      "timestamp": "2026-12-02T10:30:00Z",
      "event_type": "docker_operation",
      "correlation_id": "550e8400-e29b-41d4-a716-446655440000",
      "client_id": "agent",
      "status": "success",
      "operation": "build",
      "container": "frontend",
      "duration_ms": 1234.5
    }
  ],
  "total": 1,
  "limit": 100,
  "offset": 0
}
```

### Network

#### POST /network/curl

Выполняет HTTP-запрос от имени агента.

**Request:**

```json
{
  "url": "http://backend:8000/health",
  "method": "GET",
  "headers": {},
  "timeout_ms": 5000
}
```

**Response:**

```json
{
  "status_code": 200,
  "headers": { "content-type": "application/json" },
  "body": { "status": "ok" },
  "duration_ms": 50.0,
  "error": null
}
```

**Whitelist хостов:**

- `backend`, `frontend`, `secret-proxy`, `audit-logger`
- `localhost`, `127.0.0.1`
- Приватные IP: `172.*`, `10.*`, `192.168.*`

#### GET /network/health/{service}

Проверяет здоровье внутреннего сервиса.

**Response:**

```json
{
  "service": "backend",
  "available": true,
  "status_code": 200,
  "response": { "status": "ok" }
}
```

### System

#### GET /health

Health-check сервиса.

**Response:**

```json
{
  "status": "ok",
  "service": "infra-proxy",
  "version": "0.1.0",
  "docker": {
    "docker_available": true,
    "docker_version": "24.0.7",
    "containers_running": 3,
    "containers_total": 5,
    "allowed_containers": ["backend", "frontend"],
    "allowed_operations": ["build", "restart", "logs"]
  }
}
```

## Error Codes

| Code                      | HTTP Status | Description                                 |
| ------------------------- | ----------- | ------------------------------------------- |
| `operation_not_allowed`   | 403         | Операция не разрешена политикой             |
| `container_not_allowed`   | 403         | Контейнер не входит в разрешённый стек      |
| `confirmation_required`   | 400         | Destructive operation требует подтверждения |
| `rate_limit_exceeded`     | 429         | Превышен лимит запросов                     |
| `container_not_found`     | 404         | Контейнер не найден в Docker                |
| `docker_operation_error`  | 500         | Ошибка при выполнении Docker-операции       |
| `docker_connection_error` | 503         | Не удалось подключиться к Docker daemon     |

````

---

## Следующий файл: `docs/SECURITY.md`

```markdown
# infra-proxy Security Model

## Threat Model

### What we protect

1. **Docker daemon** — от разрушительных действий агента
2. **Other containers** — от несанкционированного доступа
3. **Network** — от exfiltration данных
4. **Audit trail** — от удаления/подделки логов

### Who we protect from

1. **LLM hallucinations** — агент может "сойти с ума" и начать удалять контейнеры
2. **Prompt injection** — злонамеренный промпт может заставить агента выполнить опасную команду
3. **Buggy agent code** — ошибки в коде агента могут привести к бесконечным циклам

### What we don't protect from (yet)

1. **Compromised agent** — если сам агент скомпрометирован, он может обойти политики
2. **Root access to host** — если атакующий имеет root на хосте, он может всё
3. **Docker socket exposure** — если socket проброшен не только в infra-proxy

## Security Controls

### 1. Whitelist by Default

Всё, что не разрешено явно — запрещено.

**Operations whitelist:**
- `build`, `restart`, `logs`, `curl`, `exec`, `health`

**Containers whitelist:**
- Задаётся через `INFRA_ALLOWED_CONTAINERS`
- Пустой список = доступ запрещён ко всем

### 2. Confirmation for Destructive Operations

Операции `rm` и `stop` требуют явного подтверждения через `confirm=true`.

**Why:** защита от LLM-галлюцинаций. Если модель решит "почистить систему", ей придётся явно передать флаг.

### 3. Rate Limiting

60 запросов в минуту на одного клиента.

**Why:** защита от бесконечных циклов. Если агент попал в цикл `build → error → build → error`, rate limiter остановит это.

### 4. Network Whitelist

Агент может делать HTTP-запросы только к разрешённым хостам:
- Внутренние сервисы: `backend`, `frontend`, `secret-proxy`, `audit-logger`
- Localhost: `localhost`, `127.0.0.1`
- Private IPs: `172.*`, `10.*`, `192.168.*`

**Why:** защита от exfiltration. Агент не может отправить данные на внешний сервер.

### 5. Audit Trail

Каждое действие логируется:
- HTTP-запросы
- Docker-операции
- Нарушения политик
- Ошибки

**Why:** возможность анализа поведения агента, расследование инцидентов, compliance.

### 6. Isolation

- infra-proxy имеет доступ к Docker socket, но агент — нет
- Агент общается с infra-proxy только через HTTP API
- Все коммуникации внутри Docker-сети (нет exposure наружу)

## Security Recommendations

### For Production

1. **Add authentication** — JWT или mTLS между агентом и infra-proxy
2. **Add command whitelist for exec** — разрешить только `ls`, `cat`, `curl`, не `rm`, `chmod`, etc.
3. **Add sensitive data filtering** — не логировать токены, пароли в audit
4. **Add persistence for rate limiter** — Redis вместо in-memory
5. **Add alerting** — алерты при нарушениях политик
6. **Rotate audit logs** — архивировать старые логи
7. **Use read-only Docker socket** — если агенту не нужно создавать контейнеры

### For Multi-tenant

1. **Namespace isolation** — каждый агент видит только свои контейнеры
2. **Per-tenant rate limits** — разные лимиты для разных клиентов
3. **Tenant-aware audit** — логировать tenant_id в каждом событии
4. **Resource quotas** — лимиты на CPU, RAM, disk для каждого агента

## Incident Response

### If infra-proxy is compromised

1. Revoke Docker socket access
2. Rotate all secrets that agent could access
3. Review audit logs for suspicious activity
4. Rebuild infra-proxy from clean image

### If audit-logger is compromised

1. Audit logs may be incomplete or falsified
2. Rely on Docker daemon logs as backup
3. Rebuild audit-logger from clean image
4. Investigate how attacker gained access

### If agent is compromised

1. Isolate agent container (disconnect from network)
2. Review audit logs for all agent actions
3. Check if agent accessed sensitive data
4. Rotate all secrets agent could access
5. Rebuild agent from clean image

## Compliance

### 152-ФЗ (Russian Data Protection)

- Audit logs contain no personal data (only operation metadata)
- Secrets stored in secret-proxy, not in infra-proxy
- Access to audit logs can be restricted by role

### SOC2

- Audit trail provides evidence of controls
- Rate limiting prevents abuse
- Whitelist approach minimizes attack surface

### GDPR

- No personal data in audit logs
- Right to erasure: audit logs can be deleted after retention period
- Data minimization: only log what's necessary for security
````

---

Все файлы созданы. Структура проекта `infra-proxy` полностью готова к запуску.

Для запуска:

```bash
cd infra-proxy
docker compose up --build
```

Сервис будет доступен на `http://localhost:8001`.

Документация API — на `http://localhost:8001/docs` (Swagger UI).
