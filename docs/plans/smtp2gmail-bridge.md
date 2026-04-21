# SMTP2Gmail Bridge: System Design

## 1. Overview
The SMTP2Gmail Bridge is a boundary adapter service that accepts incoming emails via SMTP and forwards them to a target recipient using the Gmail API. It follows Hexagonal Architecture to ensure business logic remains isolated from protocol-specific details (SMTP/MIME) and vendor SDKs (Google API).

## 2. System Flow
The message flow is designed to be asynchronous to prevent blocking the SMTP ingress layer.

```mermaid
graph LR
    User[SMTP Client] -->|MIME Message| SMTPA[SMTP Adapter]
    SMTPA -->|Raw Content| DM[Domain Mapper]
    DM -->|InboundEmail DVO| Q[Internal Queue]
    Q -->|Process| DP[Delivery Processor]
    DP -->|Forward| GA[Gmail API Adapter]
    GA -->|HTTPS| GAPI[Gmail API]
```

1.  **Inbound SMTP (aiosmtpd)**: Listens on port 25. Authenticates (if configured) and receives the raw MIME message.
2.  **Domain Mapper**: Parses the MIME structure into the normalized `InboundEmail` domain model.
3.  **Handoff**: Messages are pushed into an internal `asyncio.Queue` or handed off to an `asyncio.TaskGroup`.
4.  **Outbound Egress (Gmail API)**: A worker picks up the message and uses the `google-api-python-client` to reconstruct and send the email.

## 3. Async Strategy
To keep the SMTP server responsive (acknowledging receipt quickly), we decouple the ingress from the egress:
-   **Internal Queue**: An `asyncio.Queue` stores normalized messages.
-   **Worker Pool**: One or more background workers process the queue.
-   **Task Management**: Use `asyncio.TaskGroup` (Python 3.11+) for structured concurrency and safe cleanup of background tasks during shutdown.

## 4. Error Handling & Resilience
Failures are categorized to determine the correct SMTP response and retry behavior.

| Failure Type | Description | SMTP Code | Action |
| :--- | :--- | :--- | :--- |
| **Authentication** | Gmail API token/auth failure | 451 | Log error; keep message in queue; human intervention. |
| **Network/Gmail Down** | Transient API or network error | 421 | Temporary failure; retry with exponential backoff. |
| **Malformed Message** | Domain mapping failed | 550 | Permanent failure; reject message. |
| **Rate Limit** | Gmail API quota reached | 421 | Back off; retry later. |
| **Internal Error** | Unexpected process crash | 451 | Log stack trace; retry if possible. |

### Retry Logic
-   Transient errors trigger a retry mechanism (e.g., using `tenacity`).
-   Unrecoverable errors are logged and moved to a Dead Letter Queue (DLQ) if persistence is enabled.

## 5. Docker Environment (amster2k2x Standard)
The service is containerized using `python:3.14-slim-bookworm`.

### Configuration
-   **Ports**: `25` (SMTP) mapped to host or internal network.
-   **Volumes**:
    -   `/app/secrets/token.json`: Stored Gmail OAuth tokens.
    -   `/app/secrets/credentials.json`: Google Cloud Console app credentials.
-   **Environment Variables**:
    -   `SMTP_HOSTNAME`: Server identification.
    -   `GMAIL_USER_ID`: The "me" or specific email address for the API.
    -   `LOG_LEVEL`: Controlling observability.

## 6. Security
-   **TLS**: SMTP ingress should enforce `STARTTLS` where possible.
-   **Sanitization**: Raw MIME is sanitized during mapping to prevent injection attacks into the delivery layer.
-   **Rootless**: Container executes as a non-privileged user (UID 1000).

## 7. Semantic Versioning
The project follows [Semantic Versioning 2.0.0](https://semver.org/): `MAJOR.MINOR.PATCH`.

| Segment | Increment when… |
| :--- | :--- |
| `MAJOR` | A breaking change is made (e.g. incompatible env var rename, changed queue contract). |
| `MINOR` | New backward-compatible functionality is added (e.g. new egress adapter, new auth mode). |
| `PATCH` | Backward-compatible bug fixes or dependency updates. |

### Single Source of Truth
The version is declared **once** in `pyproject.toml` under `[project] version`.
At runtime it is read via `importlib.metadata` from `app/_version.py` — no duplication:

```python
from app._version import __version__   # e.g. "0.1.0"
```

The version is logged at every startup:
```
INFO  app.main  smtp2api version 0.1.0 starting
```

### Release Workflow
1. Update `version` in `pyproject.toml`.
2. Commit with message `chore(release): v<version>`.
3. Tag the commit: `git tag -a v<version> -m "v<version>"`.
4. Push tag: `git push origin v<version>`.
5. Rebuild Docker image — the version is baked in at install time.
