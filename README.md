# SMTP2API

SMTP2API is a high-performance, asynchronous SMTP-to-Gmail bridge. It allows legacy systems and applications that only support SMTP to send emails through the modern Gmail API securely.

## 🚀 Features

- **SMTP Ingress**: Receives emails via standard SMTP protocol (default port `8025`).
- **Gmail Egress**: Forwards emails via the official Google Gmail API.
- **Hexagonal Architecture**: Clean separation between protocol adapters and domain logic.
- **Docker First**: Fully containerized using `python:3.14-slim-bookworm` with a non-root user.
- **OAuth2 Protected**: Secure credential management with automatic token refresh.
- **Async Processing**: Fully non-blocking I/O using Python's `asyncio` and `aiosmtpd`.
- **Thread-Safe**: Safely crosses thread boundaries between the SMTP server and the delivery loop.
- **Observability**: Structured logs, healthchecks, and delivery status tracking.

## 🛠️ Stack & Solutions

- **Language**: [Python 3.14+](https://www.python.org/)
- **SMTP Server**: [aiosmtpd](https://github.com/aio-libs/aiosmtpd) for high-performance async SMTP handling.
- **API Client**: [google-api-python-client](https://github.com/googleapis/google-api-python-client) for Gmail API interaction.
- **Architecture**: **Hexagonal (Ports and Adapters)** ensuring core logic remains independent of transport layers.
- **Containerization**: **Docker** with a two-stage build for minimal image size and enhanced security.
- **Networking**: Custom bridge network (`opt_bot_network`) for secure cross-container communication.

## 📦 Installation & Setup

### 1. Google Cloud Project Setup

To use the Gmail API, you must configure a Google Cloud project:

1.  **Create/Select a Project**: Go to the [Google Cloud Console](https://console.cloud.google.com/).
2.  **Enable Gmail API**: 
    - Navigate to **APIs & Services > Library**.
    - Search for "Gmail API" and click **Enable**.
3.  **Configure OAuth Consent Screen**:
    - Go to **APIs & Services > OAuth consent screen**.
    - Choose **Internal** (if using Google Workspace) or **External**.
    - Add the scope: `https://www.googleapis.com/auth/gmail.send`.
    - (If External) Add your email to **Test users**.
4.  **Create Credentials**:
    - Go to **APIs & Services > Credentials**.
    - Click **Create Credentials > OAuth client ID**.
    - Select **Desktop App** as the application type.
    - Download the JSON file and rename it to `credentials.json`.

### 2. Configuration & Secrets

1.  **Environment Variables**:
    ```bash
    cp .env.example .env
    ```
2.  **Mount Credentials**:
    Create a local `secrets` directory and place your `credentials.json` inside:
    ```bash
    mkdir -p secrets
    mv path/to/your/credentials.json secrets/
    ```

### 3. Generate OAuth Token. Since Docker containers usually run without a browser, the application implements a **Headless Console Flow**.

**Using Docker Compose**:
```bash
# Run interactively for the first time to complete OAuth
docker compose run --rm smtp2api
```

**Steps**:
1.  Check the container logs for a Google Authorization URL.
2.  Open the URL in your local browser.
3.  Sign in and click **Allow**.
4.  The browser will redirect to `localhost` and likely show a "Connection Refused" error—**this is normal**.
5.  Copy the `code` parameter from the URL in your address bar (e.g., `?code=4/0Af...`).
6.  Paste the code back into the terminal where the container is running.
7.  `token.json` will be saved to your `secrets/` folder, and you can now start the service normally.

---

## 🏃 Running the Service

Once authorized, start the service in detached mode:

```bash
docker compose up -d
```

Point your application's SMTP settings to:
- **Host**: `localhost` (Internal network: `smtp2api`)
- **Port**: `25` (Maps to internal `8025`)
- **Encryption**: None / STARTTLS (As configured via `SMTP_AUTH_REQUIRE_TLS`)
- **Authentication**: Optional (As configured via `SMTP_REQUIRE_AUTH`)

## 📊 Status & Monitoring

Check live Gmail OAuth2 token validity and queue/delivery counts inside the running container:

```bash
docker exec smtp2api python -m app.status
docker exec smtp2api python -m app.status --json
```

Exits `0` when the Gmail API token is valid and `1` when invalid, expired, or unreachable. The internal status server binds to `127.0.0.1:8080` (`STATUS_HOST` / `STATUS_PORT`).

## 🏗️ Project Structure

- `app/adapters/inbound/`: SMTP protocol handler and MIME parser.
- `app/adapters/outbound/`: Gmail API client and OAuth manager.
- `app/domain/models/`: Agnostic email and attachment data models.
- `app/main.py`: Application wiring, delivery worker, and signal handling.
- `app/_version.py`: Metadata-driven versioning
- `app/domain/models/`: Agnostic email data models.
- `app/main.py`: Application wiring and entry point.

## 🏷️ Versioning & Releases (SemVer)

CI and releases are automated via the 5-stage pipeline in [ci-release.yml](.github/workflows/ci-release.yml) (`lint` → `test` → `build` → `scan` → `package`):

1. **Lint**: `ruff` lint/format checks and `mypy` type checking.
2. **Test**: Fast unit tests (`pytest -m "not integration"`), followed by real-socket integration tests (`pytest -m integration`).
3. **Build**: Builds the `linux/amd64` Docker image and runs container smoke tests.
4. **Scan Image**: Scans the built image with Trivy and blocks on fixable `CRITICAL` vulnerabilities.
5. **Package**: On `main` merges with a SemVer bump, pushes multi-arch (`linux/amd64`, `linux/arm64`) images to **GHCR** (`ghcr.io/sammosdev/smtp2api`) and **Docker Hub** (`<DOCKERHUB_USERNAME>/smtp2api`), then creates the `vX.Y.Z` git tag and GitHub Release.

Releases use **Conventional Commits** and `setuptools-scm`:

- `fix:` / `perf:` → **patch** (`0.1.1` → `0.1.2`)
- `feat:` → **minor** (`0.1.1` → `0.2.0`)
- `feat!:` / `fix!:` / `BREAKING CHANGE:` → **major** (`0.1.1` → `1.0.0`)
- `chore:`, `docs:`, `ci:`, `test:` → runs `lint`, `test`, `build`, and `scan` without creating a release

Each release bakes `X.Y.Z` into `app._version.__version__` and OCI image labels, and pushes `X.Y.Z`, `X.Y`, and `latest`.

**Required GitHub Actions Secrets** (for Docker Hub publishing):
- `DOCKERHUB_USERNAME`
- `DOCKERHUB_TOKEN`

