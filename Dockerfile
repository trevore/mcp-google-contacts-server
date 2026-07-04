# Build + run the contacts MCP server (HTTP transport, OAuth resource server).
# The deploy fronts it with Caddy (TLS + Anthropic-IP allowlist); the OAuth env
# (AUTH0_*) must be set or HTTP transport refuses to start.
FROM python:3.12-slim
RUN pip install --no-cache-dir uv
WORKDIR /app

# Deps first so code changes don't bust the dependency layer
COPY requirements.txt ./
RUN uv pip install --system -r requirements.txt

COPY pyproject.toml README.md LICENSE ./
COPY mcp_google_contacts_server ./mcp_google_contacts_server
RUN uv pip install --system --no-deps .

# Unprivileged user; HOME holds the mounted token.json at ~/.config/...
RUN useradd -m -u 1000 app && mkdir -p /app/.config/google-contacts-mcp && chown -R app /app
# MCP_NONINTERACTIVE: no browser in the container — fail fast instead of
# hanging in the interactive OAuth flow when the mounted token is unusable.
ENV HOME=/app \
    MCP_NONINTERACTIVE=1
USER app
EXPOSE 8000
CMD ["mcp-google-contacts", "--transport", "http", "--host", "0.0.0.0", "--port", "8000"]
