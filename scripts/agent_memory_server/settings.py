"""The server's settings, all from environment variables. Standard library only.

AGENT_MEMORY_SERVER_DATA      directory for memories.sqlite and server.lock (/data)
AGENT_MEMORY_MODELS_DIR       where a local model's checkpoint is (<data>/models;
                              the image sets /opt/agent-memory/models)
AGENT_MEMORY_QDRANT_URL       Qdrant's URL (http://qdrant:6333, the compose network)
AGENT_MEMORY_QDRANT_API_KEY   sent as api-key when Qdrant has one (optional)
AGENT_MEMORY_AUTH             "off" turns auth off (local compose only); anything
                              else, or unset, means bearer tokens (auth.py)
AGENT_MEMORY_ALLOWED_HOSTS    Host headers to answer (127.0.0.1:8765,localhost:8765)
AGENT_MEMORY_ALLOWED_ORIGINS  browser Origins to answer (none)
AGENT_MEMORY_EMBED_RETRY      seconds between embed retries (30)
AGENT_MEMORY_FTS_FALLBACK     "on" (default) falls back to SQLite FTS5 keyword
                              search with a notice when semantic search is
                              unavailable; "off" returns 503 / QueryUnavailable

Sign-in with the organization's own provider (docs/sso-plan.md). Setting
AGENT_MEMORY_OIDC_ISSUER turns it on, and then the others are required:

AGENT_MEMORY_PUBLIC_URL               the server's https origin, no path; its
                                      host and origin join the allowed ones
AGENT_MEMORY_OIDC_ISSUER              e.g. https://accounts.google.com
AGENT_MEMORY_OIDC_CLIENT_ID           the app the admin registered
AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE  a file holding its secret, never the secret
AGENT_MEMORY_EMA_ISSUER               turns on Okta zero-touch (the ID-JAG grant);
                                      must equal AGENT_MEMORY_OIDC_ISSUER

The embedder comes from AGENT_MEMORY_EMBEDDER and AGENT_MEMORY_EMBED_MODEL,
read by embedder.config_from_env().
"""

import ipaddress
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_HOSTS = ("127.0.0.1:8765", "localhost:8765")


def _csv(value, default=()):
    if value is None:
        return tuple(default)
    return tuple(item.strip().lower() for item in value.split(",") if item.strip())


def _bool_env(value, default=True, name="AGENT_MEMORY_FTS_FALLBACK"):
    if value is None or not str(value).strip():
        return default
    cleaned = str(value).strip().lower()
    if cleaned in ("on", "true", "1", "yes"):
        return True
    if cleaned in ("off", "false", "0", "no"):
        return False
    raise ValueError(f"{name} must be on or off, not {value!r}")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    models_dir: Path
    qdrant_url: str = "http://qdrant:6333"
    qdrant_api_key: str = ""
    auth: str = "on"
    allowed_hosts: tuple = DEFAULT_HOSTS
    allowed_origins: tuple = ()
    retry_seconds: float = 30.0
    public_url: str = ""
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret_file: str = ""
    ema_issuer: str = ""
    fts_fallback: bool = True

    @property
    def db_path(self):
        return self.data_dir / "memories.sqlite"

    @property
    def lock_path(self):
        return self.data_dir / "server.lock"

    @property
    def auth_off(self):
        return self.auth == "off"

    @property
    def signin_on(self):
        return bool(self.oidc_issuer)

    @property
    def ema_on(self):
        return bool(self.ema_issuer)

    def client_secret(self):
        """The provider app's secret, read from its file each time, never kept in the environment."""
        return Path(self.oidc_client_secret_file).read_text(encoding="utf-8").strip()

    def signin_problems(self):
        """What stops sign-in from starting, one line each; empty when it can start or is off."""
        if not self.signin_on:
            return ["AGENT_MEMORY_EMA_ISSUER needs sign-in: set AGENT_MEMORY_OIDC_ISSUER too"] if self.ema_on else []
        problems = []
        if self.auth_off:
            problems.append("AGENT_MEMORY_OIDC_ISSUER needs auth on; unset AGENT_MEMORY_AUTH=off")
        problems.extend(url_problems("AGENT_MEMORY_OIDC_ISSUER", self.oidc_issuer, path_ok=True))
        if not self.public_url:
            problems.append("AGENT_MEMORY_PUBLIC_URL is required for sign-in")
        else:
            problems.extend(url_problems("AGENT_MEMORY_PUBLIC_URL", self.public_url, path_ok=False))
        if not self.oidc_client_id:
            problems.append("AGENT_MEMORY_OIDC_CLIENT_ID is required for sign-in")
        if self.ema_on and self.ema_issuer != self.oidc_issuer:
            # An ID-JAG's (iss, sub) must be the one a sign-in bound to a member.
            problems.append(
                f"AGENT_MEMORY_EMA_ISSUER must equal AGENT_MEMORY_OIDC_ISSUER ({self.oidc_issuer}), not {self.ema_issuer}"
            )
        if not self.oidc_client_secret_file:
            problems.append("AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE is required for sign-in")
        else:
            try:
                if not self.client_secret():
                    problems.append(f"{self.oidc_client_secret_file} is empty")
            except OSError as error:
                problems.append(f"can't read AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE: {error.strerror or error}")
            except ValueError:
                problems.append(f"{self.oidc_client_secret_file} isn't UTF-8 text")
        return problems

    @classmethod
    def from_env(cls, environ=None):
        environ = os.environ if environ is None else environ
        data_dir = Path(environ.get("AGENT_MEMORY_SERVER_DATA") or "/data")
        models = environ.get("AGENT_MEMORY_MODELS_DIR")
        retry = environ.get("AGENT_MEMORY_EMBED_RETRY")
        public_url = (environ.get("AGENT_MEMORY_PUBLIC_URL") or "").strip()
        hosts = _csv(environ.get("AGENT_MEMORY_ALLOWED_HOSTS"), DEFAULT_HOSTS)
        origins = _csv(environ.get("AGENT_MEMORY_ALLOWED_ORIGINS"))
        if public_url and not url_problems("AGENT_MEMORY_PUBLIC_URL", public_url, path_ok=False):
            # Rebuilt as a browser writes an origin: lowercase, and the port
            # only when it isn't the scheme's default.
            parts = urlsplit(public_url)
            public_url = f"{parts.scheme.lower()}://{_host_with_port(parts)}"
            hosts = _join(hosts, _host_with_port(parts))
            origins = _join(origins, public_url)
        return cls(
            data_dir=data_dir,
            models_dir=Path(models) if models else data_dir / "models",
            qdrant_url=(environ.get("AGENT_MEMORY_QDRANT_URL") or "http://qdrant:6333").rstrip("/"),
            qdrant_api_key=environ.get("AGENT_MEMORY_QDRANT_API_KEY") or "",
            auth=(environ.get("AGENT_MEMORY_AUTH") or "on").strip().lower(),
            allowed_hosts=hosts,
            allowed_origins=origins,
            retry_seconds=float(retry) if retry else 30.0,
            public_url=public_url,
            # Kept as given: the discovery document must name this issuer
            # exactly, and some providers' issuers end in "/".
            oidc_issuer=(environ.get("AGENT_MEMORY_OIDC_ISSUER") or "").strip(),
            oidc_client_id=(environ.get("AGENT_MEMORY_OIDC_CLIENT_ID") or "").strip(),
            oidc_client_secret_file=(environ.get("AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE") or "").strip(),
            ema_issuer=(environ.get("AGENT_MEMORY_EMA_ISSUER") or "").strip(),
            fts_fallback=_bool_env(environ.get("AGENT_MEMORY_FTS_FALLBACK"), default=True),
        )


def _join(values, value):
    return values if value in values else (*values, value)


def _host_with_port(parts):
    """The Host header a browser sends for this URL: the port only when it isn't the scheme's default."""
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    default = {"https": 443, "http": 80}.get(parts.scheme)
    return f"{host}:{parts.port}" if parts.port and parts.port != default else host


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def url_problems(name, value, path_ok):
    """Why an issuer or public URL can't be used: https (http only on loopback, for tests), and no query."""
    try:
        parts = urlsplit(value)
        parts.port
    except ValueError:
        return [f"{name} is not a URL: {value!r}"]
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return [f"{name} must be an https URL, not {value!r}"]
    if parts.scheme == "http" and not is_loopback(parts.hostname):
        return [f"{name} must be https (http only on a loopback address, for tests): {value!r}"]
    if parts.query or parts.fragment or "?" in value or "#" in value or parts.username or parts.password:
        return [f"{name} can't have a query, fragment or user: {value!r}"]
    if not path_ok and parts.path not in ("", "/"):
        return [f"{name} must be an origin with no path, such as https://memory.acme.internal: {value!r}"]
    return []
