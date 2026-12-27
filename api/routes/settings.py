"""Settings management — read/write persistent YAML config."""

import ipaddress
import re
from dataclasses import replace

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from api.routes.auth import invalidate_sessions
from api.services.credentials import AUTH_FIELDS, InvalidAuth, environment_auth
from api.services.settings import get_public_settings, save_settings, get_all_configurable_fields

router = APIRouter()


class SettingsUpdate(BaseModel):
    """Partial settings update — only include fields you want to change.

    Declared fields cover core settings. Provider-specific credentials
    are accepted via extra="allow" — provider metadata drives validation.
    """
    model_config = ConfigDict(extra="allow")

    admin_user: str | None = None
    admin_pass: str | None = None
    auth_proxy_header: str | None = None
    trusted_proxy_ips: str | None = None
    api_key: str | None = None
    health_check_interval: str | None = None
    vpn_provider: str | None = None
    vpn_country: str | None = None
    vpn_city: str | None = None
    vpn_dns: str | None = None
    killswitch_enabled: str | None = None
    wg_userspace: str | None = None
    ui_enabled: str | None = None
    mqtt_enabled: str | None = None
    mqtt_broker: str | None = None
    mqtt_port: str | None = None
    mqtt_user: str | None = None
    mqtt_pass: str | None = None
    gluetun_url: str | None = None
    gluetun_api_key: str | None = None
    pia_user: str | None = None
    pia_pass: str | None = None
    wireguard_private_key: str | None = None
    wireguard_addresses: str | None = None
    port_forward_enabled: str | None = None
    port_forward_hook: str | None = None
    auto_reconnect: str | None = None
    # Watchdog tuning
    handshake_stale_seconds: str | None = None
    reconnect_threshold: str | None = None
    cooldown_seconds: str | None = None
    # Server list
    server_list_auto_update: str | None = None
    server_list_update_interval: str | None = None
    notify_webhook_url: str | None = None
    notify_gotify_url: str | None = None
    notify_gotify_token: str | None = None
    # Firewall
    firewall_vpn_input_ports: str | None = None
    firewall_outbound_subnets: str | None = None
    firewall_custom_rules_file: str | None = None
    # DNS
    dns_enabled: str | None = None
    dns_upstream: str | None = None
    dns_dot_enabled: str | None = None
    dns_cache_enabled: str | None = None
    dns_block_ads: str | None = None
    dns_block_malware: str | None = None
    dns_block_surveillance: str | None = None
    dns_custom_blocklist_url: str | None = None
    dns_blocklist_refresh_interval: str | None = None
    # Intervals
    port_forward_interval: str | None = None
    # ProtonVPN
    proton_user: str | None = None
    proton_pass: str | None = None
    # HTTP Proxy
    http_proxy_enabled: str | None = None
    http_proxy_port: str | None = None
    http_proxy_user: str | None = None
    http_proxy_pass: str | None = None
    # SOCKS5 / Shadowsocks
    socks_proxy_enabled: str | None = None
    socks_proxy_port: str | None = None
    socks_proxy_user: str | None = None
    socks_proxy_pass: str | None = None
    shadowsocks_enabled: str | None = None
    shadowsocks_port: str | None = None
    shadowsocks_password: str | None = None
    shadowsocks_cipher: str | None = None
    # Container / general
    tz: str | None = None
    vpn_enabled: str | None = None
    vpn_type: str | None = None
    wireguard_dns: str | None = None
    qbt_enabled: str | None = None
    webui_port: str | None = None
    mqtt_topic_prefix: str | None = None
    mqtt_discovery_prefix: str | None = None
    allowed_networks: str | None = None


@router.get("/settings")
async def get_settings(request: Request):
    """Get current settings (secrets masked)."""
    all_fields = get_all_configurable_fields()
    return {
        "auth_managed": bool(environment_auth()),
        "settings": get_public_settings(),
        "fields": {
            k: {"secret": v["secret"], "env": v["env"]}
            for k, v in all_fields.items()
        },
    }


@router.put("/settings")
async def update_settings(body: SettingsUpdate, request: Request):
    """Update settings. Saves to /config/tunnelvision.yml. Some changes require container restart."""
    config = request.app.state.config
    if request.state.auth_config is not config:
        return JSONResponse(status_code=401, content={"detail": "Authentication changed. Sign in again."})

    updates = {k: v for k, v in body.model_dump().items() if v is not None}

    # The previous dashboard submitted the entire form, including unchanged values.
    if AUTH_FIELDS.intersection(updates):
        current = get_public_settings()
        for key in ("admin_pass", "api_key"):
            if updates.get(key) == "********" and not current[key]:
                return JSONResponse(status_code=422, content={"detail": "Choose a value other than the secret mask."})
        updates = {k: v for k, v in updates.items() if k not in AUTH_FIELDS or v != current[k]}

    # Don't save masked placeholder values.
    updates = {k: v for k, v in updates.items() if v != "********"}
    if not updates:
        return {"message": "No changes", "settings": get_public_settings()}

    # Validate firewall-related fields
    if "firewall_vpn_input_ports" in updates:
        ports_str = updates["firewall_vpn_input_ports"]
        if ports_str:
            for port in ports_str.split(","):
                port = port.strip()
                if not re.match(r"^\d+$", port) or not (1 <= int(port) <= 65535):
                    return JSONResponse(
                        status_code=422,
                        content={"detail": f"Invalid port: {port} — must be 1-65535"},
                    )

    if "firewall_outbound_subnets" in updates:
        subnets_str = updates["firewall_outbound_subnets"]
        if subnets_str:
            for subnet in subnets_str.split(","):
                subnet = subnet.strip()
                try:
                    ipaddress.ip_network(subnet, strict=False)
                except ValueError:
                    return JSONResponse(
                        status_code=422,
                        content={"detail": f"Invalid CIDR subnet: {subnet}"},
                    )

    if "firewall_custom_rules_file" in updates:
        rules_path = updates["firewall_custom_rules_file"]
        if rules_path and (".." in rules_path or not rules_path.startswith("/config/")):
            return JSONResponse(
                status_code=422,
                content={"detail": "Custom rules file must be under /config/ with no '..'"},
            )

    auth_changed = bool(AUTH_FIELDS.intersection(updates))
    try:
        credentials = save_settings(updates)
    except InvalidAuth as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})
    except OSError:
        return JSONResponse(status_code=500, content={"detail": "Could not save settings."})

    # No await between replacing the file and publishing its credentials.
    if auth_changed:
        request.app.state.config = replace(config, **credentials)
        invalidate_sessions()

    # These fields are re-read from settings YAML at runtime — no restart needed
    hot_reload_fields = {
        "auto_reconnect",           # watchdog re-reads each tick
        "health_check_interval",    # watchdog re-reads each tick
        "handshake_stale_seconds",  # watchdog re-reads each tick
        "reconnect_threshold",      # watchdog re-reads each tick
        "cooldown_seconds",         # watchdog re-reads each tick
        "vpn_country",              # rotate endpoint re-reads
        "vpn_city",                 # rotate endpoint re-reads
        "notify_webhook_url",       # notifications re-read on send
        "notify_gotify_url",        # notifications re-read on send
        "notify_gotify_token",      # notifications re-read on send
        "dns_block_ads",            # blocklist manager re-reads periodically
        "dns_block_malware",        # blocklist manager re-reads periodically
        "dns_block_surveillance",   # blocklist manager re-reads periodically
    }
    needs_restart = bool(set(updates) - hot_reload_fields - AUTH_FIELDS)

    return {
        "message": "Settings saved to /config/tunnelvision.yml",
        "needs_restart": needs_restart,
        "auth_changed": auth_changed,
        "settings": get_public_settings(),
    }
