"""Authentication with the real Config and a temporary settings volume."""

import io
import tarfile
from collections import defaultdict

import pytest
import yaml
from starlette.requests import Request

from api.config import load_config
from api.routes import auth, events
from api.services import settings
from api.services.credentials import AUTH_FIELDS, InvalidAuth

SETTINGS = "/api/v1/settings"
LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"
BACKUP = "/api/v1/backup"
RESTORE = "/api/v1/restore"
KEY = {"X-API-Key": "integration-key"}
ACCOUNT = {"admin_user": "operator", "admin_pass": "local-password"}


@pytest.fixture(autouse=True)
def volume(app, tmp_path, monkeypatch):
    for field in AUTH_FIELDS:
        monkeypatch.delenv(field.upper(), raising=False)
        monkeypatch.delenv(field.upper() + "_SECRETFILE", raising=False)
    path = tmp_path / "tunnelvision.yml"
    monkeypatch.setattr(settings, "SETTINGS_PATH", path)
    monkeypatch.setattr(auth, "_sessions", {})
    monkeypatch.setattr(auth, "_login_attempts", defaultdict(list))
    app.state.config = load_config()
    return path


def sign_in(client, password="local-password"):
    return client.post(LOGIN, json={"username": "operator", "password": password})


@pytest.mark.parametrize("source", ["env", "file", "ui"])
def test_key_only_enforces_one_valid_key(app, client, volume, monkeypatch, source):
    if source == "env":
        monkeypatch.setenv("API_KEY", "integration-key")
    elif source == "file":
        volume.write_text("api_key: integration-key\n")
    else:
        response = client.put(SETTINGS, json={"api_key": "integration-key"})
        assert response.status_code == 200
        assert response.json()["needs_restart"] is False
        assert client.get(SETTINGS).status_code == 401
    app.state.config = load_config()
    for headers in ({}, {"X-API-Key": ""}, {"X-API-Key": "incorrect"},
                    [("X-API-Key", "integration-key"), ("X-API-Key", "integration-key")]):
        assert client.get(SETTINGS, headers=headers).status_code == 401
        assert client.get(BACKUP, headers=headers).status_code == 401
        assert client.put(SETTINGS, headers=headers, json={"api_key": ""}).status_code == 401
    assert client.get(SETTINGS, headers=KEY).status_code == 200
    assert client.get(BACKUP, headers=KEY).status_code == 200
    assert client.get(ME).json() == {"authenticated": False, "login_required": False, "api_key_required": True}
    assert client.get(ME, headers=KEY).json()["user"] == "api"
    assert sign_in(client).status_code == 401


def test_ui_login_and_key_work_immediately_and_after_restart(app, client, volume):
    assert client.get(SETTINGS).status_code == 200
    response = client.put(SETTINGS, json={**ACCOUNT, "api_key": "integration-key"})
    assert response.status_code == 200
    assert response.json()["auth_changed"] and not response.json()["needs_restart"]
    assert volume.stat().st_mode & 0o777 == 0o600
    stored = yaml.safe_load(volume.read_text())
    assert stored["admin_pass_hash"].startswith("$argon2id$")
    assert "api_key_hash" in stored
    for secret in ("local-password", "integration-key"):
        assert secret not in volume.read_text()
        assert secret not in response.text
    for field in ("api_key", "admin_pass"):
        assert response.json()["settings"][field] == "********"
        assert stored[field + "_hash"] not in response.text
    assert client.get(BACKUP).status_code == 401
    assert client.put(SETTINGS, json={"api_key": ""}).status_code == 401
    assert client.get(SETTINGS, headers=KEY).status_code == 200
    app.state.config = load_config()
    assert client.get(SETTINGS).status_code == 401
    assert client.get(SETTINGS, headers=KEY).status_code == 200
    assert client.get(SETTINGS, headers={"X-API-Key": stored["api_key_hash"]}).status_code == 401
    assert sign_in(client, stored["admin_pass_hash"]).status_code == 401
    assert sign_in(client).status_code == 200
    assert client.get(SETTINGS).status_code == 200
    assert client.get(SETTINGS, headers={"X-API-Key": "wrong"}).status_code == 401


def test_legacy_migration_is_idempotent(app, client, volume):
    volume.write_text(yaml.safe_dump({**ACCOUNT, "vpn_country": "ch", "api_key": "integration-key"}))
    app.state.config = load_config()
    migrated = volume.read_text()
    assert "local-password" not in migrated and "integration-key" not in migrated
    assert yaml.safe_load(migrated)["vpn_country"] == "ch"
    assert client.get(SETTINGS).status_code == 401
    assert client.get(SETTINGS, headers=KEY).status_code == 200
    app.state.config = load_config()
    assert volume.read_text() == migrated
    assert sign_in(client).status_code == 200


def test_rotation_invalidates_old_credentials_and_sessions(client, volume):
    client.put(SETTINGS, json={**ACCOUNT, "api_key": "integration-key"})
    assert sign_in(client).status_code == 200
    old = yaml.safe_load(volume.read_text())
    response = client.put(SETTINGS, json={"admin_pass": "********", "api_key": "********", "vpn_city": "Oslo"})
    assert not response.json()["auth_changed"]
    assert yaml.safe_load(volume.read_text()) == {**old, "vpn_city": "Oslo"}
    assert client.get(SETTINGS).status_code == 200
    assert client.put(SETTINGS, json={"admin_pass": "new-password", "api_key": "new-key"}).status_code == 200
    assert client.get(SETTINGS).status_code == 401
    assert client.get(SETTINGS, headers=KEY).status_code == 401
    assert client.get(SETTINGS, headers={"X-API-Key": "new-key"}).status_code == 200
    assert sign_in(client).status_code == 401
    assert sign_in(client, "new-password").status_code == 200


def test_environment_auth_cannot_be_extended_by_yaml(app, client, volume, monkeypatch):
    volume.write_text(yaml.safe_dump({**ACCOUNT, "api_key": "old-key"}))
    secret = volume.parent / "secret"
    secret.write_text("integration-key\n")
    monkeypatch.setenv("API_KEY", "fallback")
    monkeypatch.setenv("API_KEY_SECRETFILE", str(secret))
    app.state.config = load_config()
    assert client.get(SETTINGS, headers={"X-API-Key": "old-key"}).status_code == 401
    assert client.get(SETTINGS, headers={"X-API-Key": "fallback"}).status_code == 401
    response = client.get(SETTINGS, headers=KEY).json()
    assert response["auth_managed"] and response["settings"]["admin_user"] == ""
    assert sign_in(client).status_code == 401
    assert client.put(SETTINGS, headers=KEY, json=ACCOUNT).status_code == 422
    assert client.put(SETTINGS, headers=KEY, json={"vpn_city": "Paris"}).status_code == 200
    assert "integration-key" not in volume.read_text()


def test_environment_mixed_auth_is_not_copied_to_disk(app, client, volume, monkeypatch):
    monkeypatch.setenv("ADMIN_USER", "operator")
    monkeypatch.setenv("ADMIN_PASS", "local-password")
    monkeypatch.setenv("API_KEY", "integration-key")
    monkeypatch.setenv("PIA_PASS", "vpn-password")
    app.state.config = load_config()
    assert client.get(SETTINGS).status_code == 401
    assert client.get(SETTINGS, headers=KEY).status_code == 200
    assert sign_in(client).status_code == 200
    response = client.put(SETTINGS, json={"admin_user": "operator", "api_key": "********", "vpn_city": "Paris"})
    assert response.status_code == 200
    assert yaml.safe_load(volume.read_text()) == {"vpn_city": "Paris"}


@pytest.mark.parametrize("content", ["", "bad: [", "[]", "admin_pass: orphan", "api_key: null",
                                    "admin_user: operator", "api_key_hash: invalid"])
def test_damaged_credentials_do_not_allow_open_startup(volume, content):
    volume.write_text(content)
    with pytest.raises(InvalidAuth):
        load_config()
    assert volume.read_text() == content


def test_missing_deployment_secret_fails_closed(volume, monkeypatch):
    monkeypatch.setenv("API_KEY_SECRETFILE", str(volume.parent / "missing"))
    with pytest.raises(InvalidAuth):
        load_config()


def test_save_validation_and_write_failure_preserve_access(client, volume, monkeypatch):
    assert client.put(SETTINGS, json={"api_key": "********"}).status_code == 422
    assert client.put(SETTINGS, json={"admin_user": "operator"}).status_code == 422
    assert client.put(SETTINGS, json={**ACCOUNT, "auth_proxy_header": "Remote-User"}).status_code == 422
    assert not volume.exists()
    assert client.put(SETTINGS, json=ACCOUNT).status_code == 200
    assert sign_in(client).status_code == 200
    before = volume.read_text()
    assert client.put(SETTINGS, json={"admin_pass": ""}).status_code == 422

    def fail(*args):
        raise OSError

    monkeypatch.setattr(settings, "_write_overrides", fail)
    assert client.put(SETTINGS, json={"admin_pass": "replacement"}).status_code == 500
    assert before == volume.read_text()
    assert client.get(SETTINGS).status_code == 200
    assert sign_in(client, "replacement").status_code == 401


def test_trusted_proxy_only_never_accepts_empty_password(client, monkeypatch):
    response = client.put(SETTINGS, json={
        "admin_user": "operator", "auth_proxy_header": "Remote-User", "trusted_proxy_ips": "192.0.2.1",
    })
    assert response.status_code == 200
    assert sign_in(client, "").status_code == 401
    assert client.get(SETTINGS, headers={"Remote-User": "operator"}).status_code == 401
    monkeypatch.setattr(auth, "_is_trusted_proxy", lambda ip, trusted: True)
    assert client.get(SETTINGS, headers={"Remote-User": "operator"}).status_code == 200


def test_uninitialized_config_denies_access(app, client):
    app.state.config = None
    assert client.get(SETTINGS).status_code == 503


def test_backup_contains_only_portable_preferences(client, volume):
    for name in ("wireguard/device.conf", "openvpn/device.ovpn", "qBittorrent/config/qBittorrent.conf"):
        profile = volume.parent / name
        profile.parent.mkdir(parents=True)
        profile.write_text("private-material")
    assert client.put(SETTINGS, json={
        **ACCOUNT, "api_key": "integration-key", "wireguard_private_key": "private-material",
        "notify_webhook_url": "https://example.com/private-material", "vpn_city": "Oslo",
    }).status_code == 200
    response = client.get(BACKUP, headers=KEY)
    assert response.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        assert sorted(archive.getnames()) == ["backup-meta.json", "tunnelvision.yml"]
        assert yaml.safe_load(archive.extractfile("tunnelvision.yml")) == {"vpn_city": "Oslo"}
    client.put(SETTINGS, headers=KEY, json={"vpn_city": "Paris"})
    response = client.post(RESTORE, headers=KEY, files={"file": ("backup.tar.gz", response.content)})
    assert response.status_code == 200
    assert yaml.safe_load(volume.read_text())["vpn_city"] == "Oslo"
    assert client.get(SETTINGS).status_code == 401
    assert sign_in(client).status_code == 200


def test_legacy_restore_cannot_replace_auth_or_secrets(client, volume):
    client.put(SETTINGS, json={"api_key": "integration-key", "wireguard_private_key": "existing"})
    before = yaml.safe_load(volume.read_text())
    payload = yaml.safe_dump({**ACCOUNT, "api_key": "", "wireguard_private_key": "other", "vpn_country": "fr"})
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("tunnelvision.yml")
        info.size = len(payload.encode())
        archive.addfile(info, io.BytesIO(payload.encode()))
    response = client.post(RESTORE, headers=KEY, files={"file": ("old.tar.gz", buf.getvalue())})
    assert response.status_code == 200
    assert yaml.safe_load(volume.read_text()) == {**before, "vpn_country": "fr"}
    assert client.get(SETTINGS).status_code == 401
    assert client.get(SETTINGS, headers=KEY).status_code == 200


def test_clearing_one_method_keeps_the_other(app, client):
    assert client.put(SETTINGS, json={**ACCOUNT, "api_key": "integration-key"}).status_code == 200
    assert client.put(SETTINGS, json={"api_key": ""}, headers=KEY).status_code == 200
    app.state.config = load_config()
    assert client.get(SETTINGS, headers=KEY).status_code == 401
    assert sign_in(client).status_code == 200
    assert client.put(SETTINGS, json={"admin_user": "", "admin_pass": ""}).status_code == 200
    app.state.config = load_config()
    assert client.get(ME).json()["user"] == "anonymous"


def test_setup_writes_require_auth_when_configured(client):
    assert client.put(SETTINGS, json={"api_key": "integration-key"}).status_code == 200
    assert client.get("/api/v1/setup/status").status_code == 200
    assert client.post("/api/v1/setup/complete", json={}).status_code == 401


@pytest.mark.asyncio
async def test_event_stream_stops_after_authentication_is_enabled(app, monkeypatch):
    monkeypatch.setattr(events, "_clients", [])
    request = Request({"type": "http", "app": app, "headers": []})
    response = await events.event_stream(request)
    await anext(response.body_iterator)
    settings.save_settings({"api_key": "integration-key"})
    app.state.config = load_config()
    events.broadcast("health", {})
    with pytest.raises(StopAsyncIteration):
        await anext(response.body_iterator)
    assert not events._clients


def test_invalid_archive_cannot_replace_preferences(client, volume):
    assert client.put(SETTINGS, json={"vpn_city": "Paris"}).status_code == 200
    before = volume.read_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("tunnelvision.yml")
        info.type = tarfile.SYMTYPE
        info.linkname = "old.yml"
        archive.addfile(info)
    for data in (b"invalid", buf.getvalue()):
        assert client.post(RESTORE, files={"file": ("bad.tar.gz", data)}).status_code == 422
        assert volume.read_bytes() == before
