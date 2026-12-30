"""Connection address shared by Telegram onboarding and the MCP route."""

PUBLIC_HOST = "lbot.zapleo.com"
# Vera's hub calls the container directly over the shared docker network.
INTERNAL_HOST = "sniffer-dashboard"
HOSTS = frozenset({PUBLIC_HOST, INTERNAL_HOST})
ALLOWED_HOSTS = [PUBLIC_HOST, f"{PUBLIC_HOST}:443", f"{INTERNAL_HOST}:8005"]
MOUNT = "/mcp"
MCP_PATH = "/catalog"
MCP_URL = f"https://{PUBLIC_HOST}{MOUNT}{MCP_PATH}"
PERSONAL_PATH = "/personal"
PERSONAL_URL = f"https://{PUBLIC_HOST}{MOUNT}{PERSONAL_PATH}"
OWNER_PATH = "/owner"
