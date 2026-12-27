"""Portable preferences. Raw VPN, qBittorrent and authentication files stay local."""

import gzip
import io
import json
import tarfile
import zlib
from datetime import datetime, timezone
from typing import Any

import yaml  # type: ignore[import-untyped]
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse

from api.services.settings import read_overrides, save_settings

router = APIRouter()

# New settings are private until explicitly reviewed. Even fields marked
# non-secret can contain credentials (webhook URLs, account IDs, etc.).
PORTABLE_FIELDS = {
    "tz", "vpn_provider", "vpn_type", "vpn_country", "vpn_city", "wg_userspace",
    "health_check_interval", "auto_reconnect", "handshake_stale_seconds",
    "reconnect_threshold", "cooldown_seconds", "server_list_auto_update",
    "server_list_update_interval", "dns_cache_enabled", "dns_dot_enabled",
    "dns_block_ads", "dns_block_malware", "dns_block_surveillance",
    "dns_blocklist_refresh_interval", "port_forward_interval",
}
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024
MAX_SETTINGS_BYTES = 256 * 1024


def _portable(settings: dict[str, Any]) -> dict[str, str]:
    return {
        key: value for key, value in settings.items()
        if key in PORTABLE_FIELDS and isinstance(value, str)
    }


@router.get("/backup")
async def create_backup():
    """Export non-sensitive preferences only. Never archive raw files."""
    buf = io.BytesIO()
    now = datetime.now(timezone.utc)
    meta = {
        "version": "2.0.0",
        "created_at": now.isoformat(),
        "type": "tunnelvision-backup",
        "scope": "preferences-only",
    }
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, content in (
            ("tunnelvision.yml", yaml.safe_dump(_portable(read_overrides())).encode()),
            ("backup-meta.json", json.dumps(meta).encode()),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))

    buf.seek(0)
    timestamp = now.strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(
        buf,
        media_type="application/gzip",
        headers={
            "Content-Disposition": f"attachment; filename=tunnelvision-preferences-{timestamp}.tar.gz",
            "Cache-Control": "no-store",
        },
    )


def _read_preferences(content: bytes) -> dict[str, str]:
    # Bound decompression before tarfile parses any headers or metadata.
    with gzip.GzipFile(fileobj=io.BytesIO(content)) as compressed:
        data = compressed.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ValueError
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        members = [m for m in archive if m.name == "tunnelvision.yml"]
        if len(members) != 1:
            raise ValueError
        member = members[0]
        if not member.isfile() or not 0 < member.size <= MAX_SETTINGS_BYTES:
            raise ValueError
        stream = archive.extractfile(member)
        if stream is None:
            raise ValueError
        settings = yaml.safe_load(stream.read())
        if not isinstance(settings, dict):
            raise ValueError
        return _portable(settings)


@router.post("/restore")
async def restore_backup(request: Request, file: UploadFile = File(...)):
    """Merge preferences from current or legacy archives. Never extract files."""
    content = await file.read(MAX_ARCHIVE_BYTES + 1)
    if len(content) > MAX_ARCHIVE_BYTES:
        raise HTTPException(413, "Backup too large")
    try:
        updates = _read_preferences(content)
    except (ValueError, EOFError, OSError, RecursionError, tarfile.TarError, yaml.YAMLError, zlib.error):
        raise HTTPException(422, "Invalid preferences backup") from None
    if request.state.auth_config is not request.app.state.config:
        raise HTTPException(401, "Authentication changed. Sign in again.")
    if updates:
        save_settings(updates)
    return {
        "success": True,
        "restored": sorted(updates),
        "message": "Only portable preferences were merged. Restart the container to apply them.",
    }
