"""Authentication sources and verifiers for the single-user API."""

import hashlib
import ipaddress
import os
import re
import secrets
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

AUTH_FIELDS = frozenset({"admin_user", "admin_pass", "api_key", "auth_proxy_header", "trusted_proxy_ips"})
HASH_FIELDS = {"admin_pass_hash", "api_key_hash"}


class InvalidAuth(ValueError):
    """Safe to display. Never include the submitted credentials."""


def environment_auth() -> dict[str, str]:
    """A deployment that sets authentication owns the entire access policy.

    An old, potentially untrusted settings file must never add a second way in.
    """
    values = {key: os.getenv(key.upper(), "") for key in AUTH_FIELDS}
    for key in ("admin_pass", "api_key"):
        path = os.getenv(f"{key.upper()}_SECRETFILE")
        if path:
            try:
                values[key] = Path(path).read_text().strip()
            except (OSError, UnicodeError):
                raise InvalidAuth(f"Cannot read {key.upper()}_SECRETFILE") from None
            if not values[key]:
                raise InvalidAuth(f"{key.upper()}_SECRETFILE is empty")
    return values if any(values.values()) else {}


def hash_password(password: str) -> str:
    return Argon2id(
        salt=secrets.token_bytes(16), length=32, iterations=2, lanes=1, memory_cost=19 * 1024,
    ).derive_phc_encoded(password.encode())


def verify_password(password: str, clear: str, encoded: str) -> bool:
    if not password:
        return False
    if encoded:
        try:
            Argon2id.verify_phc_encoded(password.encode(), encoded)
        except InvalidKey:
            return False
        return True
    return bool(clear) and secrets.compare_digest(password.encode(), clear.encode())


def hash_api_key(key: str) -> str:
    # API keys are random bearer tokens checked on every request.
    return hashlib.sha256(key.encode()).hexdigest()


def protect_credentials(settings: dict[str, Any]) -> None:
    """Replace plaintext settings (including pre-upgrade values) with verifiers."""
    for name, encode in (("admin_pass", hash_password), ("api_key", hash_api_key)):
        if name not in settings:
            continue
        value = settings.pop(name)
        if not isinstance(value, str) or (value and not value.strip()):
            raise InvalidAuth("Password and API key must be nonblank strings or empty to clear.")
        if name == "api_key" and value and not re.fullmatch(r"[!-~]+", value):
            raise InvalidAuth("Use printable ASCII characters without spaces in the API key.")
        if value:
            settings[name + "_hash"] = encode(value)
        else:
            settings.pop(name + "_hash", None)


def validated_auth(source: dict[str, Any]) -> dict[str, str]:
    """Validate before publishing a new configuration or writing it to disk."""
    values = {key: source.get(key, "") for key in AUTH_FIELDS | HASH_FIELDS}
    if any(not isinstance(v, str) or (v and not v.strip()) for v in values.values()):
        raise InvalidAuth("Invalid authentication settings.")
    key_hash = values["api_key_hash"]
    password_hash = values["admin_pass_hash"]
    if "api_key_hash" in source and not re.fullmatch("[0-9a-f]{64}", key_hash):
        raise InvalidAuth("Invalid stored API key verifier.")
    if "admin_pass_hash" in source and not re.fullmatch(
        r"\$argon2id\$v=19\$m=19456,t=2,p=1\$[A-Za-z0-9+/]{22}\$[A-Za-z0-9+/]{43}", password_hash,
    ):
        raise InvalidAuth("Invalid stored password verifier.")

    user = values["admin_user"]
    password = values["admin_pass"] or password_hash
    header = values["auth_proxy_header"]
    trusted = values["trusted_proxy_ips"]
    if header and not re.fullmatch(r"[A-Za-z0-9_-]+", header):
        raise InvalidAuth("Invalid proxy header name.")
    if trusted:
        try:
            for entry in trusted.split(","):
                ipaddress.ip_network(entry.strip(), strict=False)
        except ValueError:
            raise InvalidAuth("Enter the trusted proxy IP addresses or CIDRs separated by commas.") from None
    if not user and (password or header or trusted):
        raise InvalidAuth("Set an admin username for password or proxy authentication.")
    if user and not (password or (header and trusted)):
        raise InvalidAuth("Set a password or configure a trusted proxy for the admin user.")
    return values
