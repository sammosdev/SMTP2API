# SMTP2API

SMTP2API is a high-performance, asynchronous SMTP-to-Gmail bridge. It allows legacy systems and applications that only support SMTP to send emails through the modern Gmail API securely.

## 🚀 Features

- **SMTP Ingress**: Receives emails via standard SMTP protocol.
- **Gmail Egress**: Forwards emails via the official Google Gmail API.
- **Hexagonal Architecture**: Clean separation between protocol adapters and domain logic.
- **Docker First**: Fully containerized with a lightweight footprint.
- **OAuth2 Protected**: Secure credential management with automatic token refresh.
- **Async Processing**: non-blocking I/O using Python's `asyncio`.

## 🛠️ Stack & Solutions

- **Language**: [Python 3.12+](https://www.python.org/)
- **SMTP Server**: [aiosmtpd](https://github.com/aio-libs/aiosmtpd) for high-performance async SMTP handling.
- **API Client**: [google-api-python-client](https://github.com/googleapis/google-api-python-client) for Gmail API interaction.
- **Architecture**: **Hexagonal (Ports and Adapters)** to ensure the core logic remains independent of the transport layers.
- **Containerization**: **Docker** with a two-stage build for minimal image size.
- **Networking**: Custom bridge network (`bot_network`) for secure internal communication.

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

### 3. Generate OAuth Token

The first time you run the application, it will perform the OAuth2 flow to generate a `token.json` (which is then saved to the `secrets` volume/folder).

**Using Docker Compose**:
```bash
docker compose up --build
```
Check the logs. If a browser cannot be opened automatically (e.g., in a remote environment), the application will provide a URL to visit. Paste the resulting authorization code back into the terminal when prompted.

---

## 🏃 Running the Service


Point your application's SMTP settings to:
- **Host**: `localhost` (or the IP of the server running the container)
- **Port**: `25` (defaults to mapping host 25 to container 8025)
- **Encryption**: None (Plain/STARTTLS as configured)

## 🏗️ Project Structure

- `app/adapters/inbound/`: SMTP protocol handler.
- `app/adapters/outbound/`: Gmail API client.
- `app/domain/models/`: Agnostic email data models.
- `app/main.py`: Application wiring and entry point.

