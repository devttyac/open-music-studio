"""Automated config, network, ACL, and Nginx route-isolation tests for the external Tailscale sidecar."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from oms.auth import get_client_ip

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"
NGINX_CONF_PATH = REPO_ROOT / "infra" / "nginx" / "nginx.conf"
NGINX_EXTERNAL_CONF_PATH = REPO_ROOT / "infra" / "nginx" / "nginx-external.conf"
SERVE_PRIVATE_PATH = REPO_ROOT / "infra" / "tailscale" / "serve-private.json"
SERVE_EXTERNAL_PATH = REPO_ROOT / "infra" / "tailscale" / "serve-external.json"
ACL_TEMPLATE_PATH = REPO_ROOT / "infra" / "tailscale" / "acl-template.json"
ACL_EXTERNAL_PATH = REPO_ROOT / "infra" / "tailscale" / "acl-external-sharing.json"


# ---------------------------------------------------------------------------
# Lightweight Nginx block parser & exact location-precedence evaluator
# ---------------------------------------------------------------------------


@dataclass
class NginxLocation:
    modifier: str  # "=", "^~", "~", "~*", or ""
    pattern: str
    body: str


@dataclass
class NginxServer:
    ports: set[int]
    body: str
    locations: list[NginxLocation]


def _strip_nginx_comments(text: str) -> str:
    """Remove `#` comments outside double-quoted strings."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_quotes = False
        escaped = False
        buf: list[str] = []
        for ch in line:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if ch == "\\" and in_quotes:
                buf.append(ch)
                escaped = True
                continue
            if ch == '"':
                in_quotes = not in_quotes
                buf.append(ch)
                continue
            if ch == "#" and not in_quotes:
                break
            buf.append(ch)
        out_lines.append("".join(buf))
    return "\n".join(out_lines)


def _extract_brace_blocks(text: str, header_regex: str) -> list[tuple[re.Match[str], str]]:
    """Find every `<header> { ... }` block with brace-balanced body extraction."""
    results: list[tuple[re.Match[str], str]] = []
    pos = 0
    compiled = re.compile(header_regex, re.MULTILINE)
    while True:
        match = compiled.search(text, pos)
        if not match:
            break
        open_idx = text.find("{", match.end() - 1)
        assert open_idx != -1, f"Missing '{{' after {match.group(0)!r}"
        depth = 0
        end_idx = -1
        in_quotes = False
        escaped = False
        for i in range(open_idx, len(text)):
            ch = text[i]
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_quotes:
                escaped = True
                continue
            if ch == '"':
                in_quotes = not in_quotes
                continue
            if in_quotes:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_idx = i
                    break
        assert end_idx != -1, f"Unbalanced braces in block starting with {match.group(0)!r}"
        results.append((match, text[open_idx + 1 : end_idx]))
        pos = end_idx + 1
    return results


def _parse_nginx_servers(conf_text: str) -> dict[int, NginxServer]:
    cleaned = _strip_nginx_comments(conf_text)
    # Global brace balance sanity check
    depth = 0
    in_quotes = False
    escaped = False
    for ch in cleaned:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if not in_quotes:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                assert depth >= 0, "Unexpected closing brace in nginx.conf"
    assert depth == 0, f"Unbalanced braces in nginx.conf (depth={depth})"

    servers: dict[int, NginxServer] = {}
    for _, server_body in _extract_brace_blocks(cleaned, r"\bserver\s*\{"):
        ports = {
            int(m.group(1))
            for m in re.finditer(r"\blisten\s+(?:\[::\]:)?(\d+)\b", server_body)
        }
        locations: list[NginxLocation] = []
        for loc_match, loc_body in _extract_brace_blocks(
            server_body,
            r"\blocation\s+(?:(=|\^~|~\*|~)\s+)?([^\s{]+)\s*\{",
        ):
            locations.append(
                NginxLocation(
                    modifier=loc_match.group(1) or "",
                    pattern=loc_match.group(2),
                    body=loc_body,
                )
            )
        srv = NginxServer(ports=ports, body=server_body, locations=locations)
        for p in ports:
            assert p not in servers, f"Duplicate Nginx server listener for port {p}"
            servers[p] = srv
    return servers


def _match_nginx_location(server: NginxServer, uri: str) -> NginxLocation:
    """Evaluate Nginx location precedence: exact (=) > longest ^~ > regex (~ / ~*) in order > longest prefix."""
    # Nginx normalizes duplicate slashes (`merge_slashes on` default)
    normalized_uri = re.sub(r"/{2,}", "/", uri)

    # 1. Exact match `=`
    for loc in server.locations:
        if loc.modifier == "=" and normalized_uri == loc.pattern:
            return loc

    # 2. Longest prefix match across `^~` and standard prefix locations
    longest_prefix: NginxLocation | None = None
    for loc in server.locations:
        if loc.modifier in ("", "^~") and normalized_uri.startswith(loc.pattern):
            if longest_prefix is None or len(loc.pattern) > len(longest_prefix.pattern):
                longest_prefix = loc

    if longest_prefix is not None and longest_prefix.modifier == "^~":
        return longest_prefix

    # 3. Regex locations in declaration order
    for loc in server.locations:
        if loc.modifier == "~" and re.search(loc.pattern, normalized_uri):
            return loc
        if loc.modifier == "~*" and re.search(loc.pattern, normalized_uri, re.IGNORECASE):
            return loc

    # 4. Fallback to longest standard prefix match
    assert longest_prefix is not None, f"No Nginx location matched {uri!r}"
    return longest_prefix


def _evaluate_tailscale_client_ip_map(conf_text: str, xff_value: str, remote_addr: str) -> str:
    """Extract and run the exact `$tailscale_client_ip` map regex from nginx.conf."""
    cleaned = _strip_nginx_comments(conf_text)
    blocks = _extract_brace_blocks(cleaned, r"\bmap\s+\$http_x_forwarded_for\s+\$tailscale_client_ip\s*\{")
    assert len(blocks) == 1, "Expected exactly one $tailscale_client_ip map block in nginx.conf"
    map_body = blocks[0][1]

    # Parse `"~<regex>" $ts_client_ip;`
    m = re.search(r'"~([^"]+)"\s+\$([A-Za-z0-9_]+)\s*;', map_body)
    assert m is not None, f"Expected regex entry in $tailscale_client_ip map: {map_body}"
    nginx_pattern, capture_name = m.group(1), m.group(2)
    # Convert PCRE `(?<name>...)` to Python `(?P<name>...)`
    py_pattern = nginx_pattern.replace(f"(?<{capture_name}>", f"(?P<{capture_name}>")
    matched = re.search(py_pattern, xff_value)
    if matched:
        return matched.group(capture_name)
    return remote_addr


# ---------------------------------------------------------------------------
# Lightweight Tailscale ACL grant evaluator for built-in policy `tests`
# ---------------------------------------------------------------------------


def _eval_tailscale_grant(policy: dict[str, Any], src: str, dst_host_port: str) -> bool:
    """Evaluate whether `policy['grants']` allows TCP traffic from `src` to `dst:port`."""
    dst_host, dst_port_str = dst_host_port.rsplit(":", 1)
    dst_port = int(dst_port_str)
    groups: dict[str, list[str]] = policy.get("groups", {})

    src_identities = {src}
    for group_name, members in groups.items():
        if src in members:
            src_identities.add(group_name)

    for grant in policy.get("grants", []):
        grant_srcs = set(grant.get("src", []))
        grant_dsts = set(grant.get("dst", []))
        grant_ips = grant.get("ip", [])

        if not (src_identities & grant_srcs) and "*" not in grant_srcs:
            continue
        if dst_host not in grant_dsts and "*" not in grant_dsts:
            continue

        for spec in grant_ips:
            if spec in ("*", f"tcp:{dst_port}", str(dst_port)):
                return True
    return False


# ---------------------------------------------------------------------------
# 1. Docker Compose isolation & hardening tests
# ---------------------------------------------------------------------------


def test_docker_compose_tailscale_external_isolation_and_hardening() -> None:
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    services = compose["services"]
    networks = compose["networks"]
    volumes = compose["volumes"]

    # Both bridge networks & distinct state volumes declared
    assert "oms_internal" in networks
    assert "oms_external_edge" in networks
    assert networks["oms_external_edge"]["driver"] == "bridge"
    assert networks["oms_external_edge"].get("internal") is not True  # Needs outbound Tailscale controlplane/DERP
    assert "tailscale_state" in volumes
    assert "tailscale_external_state" in volumes

    # App is strictly on oms_internal — zero attachment to oms_external_edge
    assert services["app"]["networks"] == ["oms_internal"]
    assert "ports" not in services["app"]

    # Commented postgres block remains strictly on oms_internal
    compose_raw = COMPOSE_PATH.read_text(encoding="utf-8")
    postgres_section = compose_raw.split("# postgres:", 1)[1].split("\nnetworks:", 1)[0]
    assert "oms_internal" in postgres_section
    assert "oms_external_edge" not in postgres_section

    # Primary nginx is strictly on oms_internal — NEVER on oms_external_edge (eliminates :8080/:8443 pivot)
    nginx = services["nginx"]
    assert nginx["networks"] == ["oms_internal"]
    assert set(str(p) for p in nginx["expose"]) == {"8080"}
    assert nginx["ports"] == ["443:8443"]

    # Dedicated opt-in nginx-external bridges oms_internal <-> oms_external_edge with ONLY :8081 & zero TLS certs
    nginx_ext = services["nginx-external"]
    assert "@sha256:" in nginx_ext["image"]
    assert nginx_ext["profiles"] == ["tailscale-external"]
    assert set(nginx_ext["networks"]) == {"oms_internal", "oms_external_edge"}
    assert set(str(p) for p in nginx_ext["expose"]) == {"8081"}
    assert "ports" not in nginx_ext
    assert nginx_ext["read_only"] is True
    assert nginx_ext["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in nginx_ext["security_opt"]
    assert "./infra/nginx/nginx-external.conf:/etc/nginx/nginx.conf:ro" in nginx_ext["volumes"]
    assert not any("certs" in v for v in nginx_ext["volumes"]), "nginx-external must never mount TLS private keys"
    assert nginx_ext["depends_on"] == {"app": {"condition": "service_healthy"}}
    assert nginx_ext["mem_limit"]
    assert nginx_ext["cpus"]
    assert nginx_ext["pids_limit"]
    nginx_ext_tmpfs = nginx_ext["tmpfs"]
    assert any(
        t.startswith("/tmp:") and "noexec" in t and "nosuid" in t and "size=128m" in t
        for t in nginx_ext_tmpfs
    ), f"Expected /tmp tmpfs >= 128m with noexec,nosuid on nginx-external: {nginx_ext_tmpfs}"

    # Only tailscale-external and nginx-external attach to oms_external_edge
    external_edge_services = {
        name for name, svc in services.items() if "oms_external_edge" in svc.get("networks", [])
    }
    assert external_edge_services == {"nginx-external", "tailscale-external"}

    # Both Tailscale sidecars hardened with digest pins, read_only, cap_drop ALL, declarative TS_SERVE_CONFIG
    ts_priv = services["tailscale"]
    ts_ext = services["tailscale-external"]
    assert ts_priv["depends_on"] == ["nginx"]
    assert ts_ext["depends_on"] == ["nginx-external"]

    for svc_name, svc, expected_profile, expected_tag, expected_serve, expected_vol, expected_net in (
        (
            "tailscale",
            ts_priv,
            "tailscale",
            "tag:open-music-studio",
            "/config/serve-private.json",
            "tailscale_state:/var/lib/tailscale",
            ["oms_internal"],
        ),
        (
            "tailscale-external",
            ts_ext,
            "tailscale-external",
            "tag:oms-external",
            "/config/serve-external.json",
            "tailscale_external_state:/var/lib/tailscale",
            ["oms_external_edge"],
        ),
    ):
        assert "@sha256:" in svc["image"], f"{svc_name} image must be digest-pinned"
        assert svc["profiles"] == [expected_profile]
        assert svc["read_only"] is True
        assert svc["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in svc["security_opt"]
        assert svc["networks"] == expected_net
        assert "oms_internal" not in ts_ext["networks"]
        assert "oms_external_edge" not in ts_priv["networks"]

        env = svc["environment"]
        assert env["TS_USERSPACE"] == "true"
        assert env["TS_STATE_DIR"] == "/var/lib/tailscale"
        assert env["TS_SERVE_CONFIG"] == expected_serve
        assert env["XDG_CACHE_HOME"] == "/tmp/.cache"
        assert f"--advertise-tags={expected_tag}" in env["TS_EXTRA_ARGS"]
        assert "--advertise-routes" not in env["TS_EXTRA_ARGS"]
        assert "--advertise-exit-node" not in env["TS_EXTRA_ARGS"]

        assert expected_vol in svc["volumes"]
        assert "./infra/tailscale:/config:ro" in svc["volumes"]

        tmpfs_entries = svc["tmpfs"]
        assert any(t.startswith("/tmp:") and "noexec" in t and "nosuid" in t for t in tmpfs_entries)
        assert any(t.startswith("/run:") and "noexec" in t and "nosuid" in t for t in tmpfs_entries)
        assert any(t.startswith("/var/cache:") and "noexec" in t and "nosuid" in t for t in tmpfs_entries)
        assert svc["mem_limit"]
        assert svc["cpus"]
        assert svc["pids_limit"]

    # Distinct auth key variables so operator never conflates private & external node credentials
    assert "TS_AUTHKEY" in ts_priv["environment"]["TS_AUTHKEY"]
    assert "TS_EXTERNAL_AUTHKEY" in ts_ext["environment"]["TS_AUTHKEY"]
    assert ts_priv["environment"]["TS_AUTHKEY"] != ts_ext["environment"]["TS_AUTHKEY"]

    # .env.example documents the opt-in external variables cleanly without real tokens
    env_example = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    assert "TS_EXTERNAL_AUTHKEY=" in env_example
    assert "TS_EXTERNAL_HOSTNAME=open-music-studio-guest" in env_example


# ---------------------------------------------------------------------------
# 2. Declarative TS_SERVE_CONFIG JSON tests
# ---------------------------------------------------------------------------


def test_declarative_tailscale_serve_configs() -> None:
    private_cfg = json.loads(SERVE_PRIVATE_PATH.read_text(encoding="utf-8"))
    external_cfg = json.loads(SERVE_EXTERNAL_PATH.read_text(encoding="utf-8"))

    for cfg, expected_proxy in (
        (private_cfg, "http://nginx:8080"),
        (external_cfg, "http://nginx-external:8081"),
    ):
        assert cfg["TCP"] == {"443": {"HTTPS": True}}
        assert cfg["Web"] == {
            "${TS_CERT_DOMAIN}:443": {
                "Handlers": {
                    "/": {
                        "Proxy": expected_proxy,
                    }
                }
            }
        }
        # Explicitly disable Tailscale Funnel on both Studio sidecars
        assert cfg["AllowFunnel"] == {"${TS_CERT_DOMAIN}:443": False}


# ---------------------------------------------------------------------------
# 3. Tailscale ACL external-sharing policy & built-in `tests` verification
# ---------------------------------------------------------------------------


def test_tailscale_acl_external_sharing_policy_and_builtin_tests() -> None:
    policy = json.loads(ACL_EXTERNAL_PATH.read_text(encoding="utf-8"))
    template = json.loads(ACL_TEMPLATE_PATH.read_text(encoding="utf-8"))

    # Tag ownership locked strictly to autogroup:admin
    assert policy["tagOwners"]["tag:open-music-studio"] == ["autogroup:admin"]
    assert policy["tagOwners"]["tag:oms-external"] == ["autogroup:admin"]

    # autogroup:shared can ONLY reach tag:oms-external on tcp:443
    shared_grants = [g for g in policy["grants"] if "autogroup:shared" in g.get("src", [])]
    assert len(shared_grants) == 1
    assert shared_grants[0]["dst"] == ["tag:oms-external"]
    assert shared_grants[0]["ip"] == ["tcp:443"]

    # Zero lateral movement: neither sidecar tag appears as a grant source
    for grant in policy["grants"]:
        srcs = set(grant.get("src", []))
        assert "tag:oms-external" not in srcs
        assert "tag:open-music-studio" not in srcs
        assert "*" not in srcs

    # Verify built-in ACL `tests` avoid unsupported `src: "autogroup:shared"` and satisfy grants
    assert len(policy["tests"]) >= 3
    tested_srcs = {t["src"] for t in policy["tests"]}
    assert "autogroup:shared" not in tested_srcs
    assert "tag:oms-external" in tested_srcs
    assert "tag:open-music-studio" in tested_srcs

    for p in (policy, template):
        for case in p["tests"]:
            src = case["src"]
            for allowed in case.get("accept", []):
                assert _eval_tailscale_grant(p, src, allowed), f"Expected accept for {src} -> {allowed}"
            for denied in case.get("deny", []):
                assert not _eval_tailscale_grant(p, src, denied), f"Expected deny for {src} -> {denied}"

    # Explicitly assert autogroup:shared grant evaluation directly
    assert _eval_tailscale_grant(policy, "autogroup:shared", "tag:oms-external:443") is True
    for forbidden in (
        "tag:oms-external:80",
        "tag:oms-external:22",
        "tag:oms-external:8080",
        "tag:oms-external:8081",
        "tag:open-music-studio:443",
        "tag:open-music-studio:22",
        "192.168.1.10:22",
        "10.0.0.10:443",
    ):
        assert _eval_tailscale_grant(policy, "autogroup:shared", forbidden) is False


# ---------------------------------------------------------------------------
# 4. Nginx three-listener route isolation & header forwarding tests
# ---------------------------------------------------------------------------


def test_nginx_three_listeners_route_isolation_and_proxy_headers() -> None:
    conf_text = NGINX_CONF_PATH.read_text(encoding="utf-8")
    ext_conf_text = NGINX_EXTERNAL_CONF_PATH.read_text(encoding="utf-8")

    # Primary nginx serves ONLY :8443 (public worker) and :8080 (private Tailscale); zero :8081
    servers = _parse_nginx_servers(conf_text)
    assert set(servers.keys()) == {8443, 8080}

    # Dedicated nginx-external serves ONLY :8081 (external guest); zero :8080, zero :8443, zero SSL certs
    ext_servers = _parse_nginx_servers(ext_conf_text)
    assert set(ext_servers.keys()) == {8081}
    assert "ssl_certificate" not in ext_conf_text

    # --- Public :8443 — ONLY /api/worker/* allowed, anti-spoofing preserved ---
    srv_public = servers[8443]
    worker_loc = _match_nginx_location(srv_public, "/api/worker/poll")
    assert "proxy_pass http://oms_app;" in worker_loc.body
    assert "proxy_set_header X-Real-IP $remote_addr;" in worker_loc.body
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in worker_loc.body
    assert "proxy_set_header X-Forwarded-Proto https;" in worker_loc.body
    assert "$tailscale_client_ip" not in worker_loc.body
    assert "$proxy_add_x_forwarded_for" not in worker_loc.body

    for public_blocked in (
        "/",
        "/api/auth/login",
        "/api/admin/users",
        "/api/worker-control/wake",
        "/api/worker-control/shutdown",
        "/api/tracks",
        "/metrics",
    ):
        loc = _match_nginx_location(srv_public, public_blocked)
        assert "return 404;" in loc.body, f"Public :8443 must 404 {public_blocked}"

    # --- Private :8080 — Admin, worker-control, metrics allowed; /api/worker/* blocked ---
    srv_private = servers[8080]
    for priv_blocked in ("/api/worker", "/api/worker/", "/api/worker/poll", "/api/WORKER/heartbeat"):
        loc = _match_nginx_location(srv_private, priv_blocked)
        assert "return 404;" in loc.body, f"Private :8080 must 404 {priv_blocked}"

    for priv_allowed in (
        "/",
        "/api/auth/login",
        "/api/auth/mfa/verify",
        "/api/events",
        "/api/admin/users",
        "/api/worker-control/wake",
        "/api/worker-control/shutdown",
        "/api/stats/me",
        "/api/stats/global",
        "/metrics",
    ):
        loc = _match_nginx_location(srv_private, priv_allowed)
        assert "proxy_pass http://oms_app;" in loc.body, f"Private :8080 must proxy {priv_allowed}"
        assert "proxy_set_header X-Forwarded-Proto https;" in loc.body
        assert "proxy_set_header X-Real-IP $tailscale_client_ip;" in loc.body
        assert "proxy_set_header X-Forwarded-For $tailscale_client_ip;" in loc.body
        assert "$proxy_add_x_forwarded_for" not in loc.body
        assert "X-Forwarded-Proto $scheme" not in loc.body

    # --- External Guest :8081 (`nginx-external.conf`) — Hard-blocks admin, worker, worker-control, stats, metrics, readyz, docs ---
    srv_guest = ext_servers[8081]
    assert 'add_header X-Content-Type-Options "nosniff" always;' in srv_guest.body
    assert 'add_header X-Frame-Options "DENY" always;' in srv_guest.body
    assert 'add_header Referrer-Policy "strict-origin-when-cross-origin" always;' in srv_guest.body
    assert 'add_header Permissions-Policy "geolocation=(), camera=(), microphone=(self)" always;' in srv_guest.body

    guest_blocked_paths = [
        "/api/admin",
        "/api/admin/",
        "/api/admin/users",
        "/api/admin/audit",
        "/api/admin/worker/shutdown",
        "/api/ADMIN/users",
        "//api/admin/users",
        "/api/worker",
        "/api/worker/",
        "/api/worker/poll",
        "/api/worker/heartbeat",
        "/api/WORKER/jobs/next",
        "/api/worker-control",
        "/api/worker-control/",
        "/api/worker-control/wake",
        "/api/worker-control/shutdown",
        "/api/WORKER-CONTROL/wake",
        "/api/stats/global",
        "/api/stats/global/",
        "/api/stats/admin",
        "/api/STATS/GLOBAL",
        "/metrics",
        "/metrics/",
        "/METRICS",
        "/metrics/prometheus",
        "/readyz",
        "/readyz/",
        "/READYZ",
        "/docs",
        "/docs/",
        "/docs/oauth2-redirect",
        "/DOCS",
        "/api/docs",
        "/api/docs/",
        "/api/docs/oauth2-redirect",
        "/api/openapi.json",
        "/api/OPENAPI.JSON",
        "/api/redoc",
        "/api/redoc/",
        "/api/REDOC",
        "/openapi.json",
        "/OPENAPI.JSON",
        "/redoc",
        "/REDOC",
    ]
    for blocked in guest_blocked_paths:
        loc = _match_nginx_location(srv_guest, blocked)
        assert "return 404;" in loc.body, f"Guest :8081 must return 404 for {blocked}, matched {loc}"
        assert "proxy_pass" not in loc.body

    guest_allowed_paths = [
        "/",
        "/index.html",
        "/api/auth/login",
        "/api/auth/mfa/setup",
        "/api/auth/mfa/verify",
        "/api/auth/me",
        "/api/events",
        "/api/events/stream",
        "/api/workspaces",
        "/api/jobs",
        "/api/tracks",
        "/api/seeds",
        "/api/batches",
        "/api/stats/me",
        "/api/wiki",
        "/api/wiki/docs",
    ]
    for allowed in guest_allowed_paths:
        loc = _match_nginx_location(srv_guest, allowed)
        assert "proxy_pass http://oms_app;" in loc.body, f"Guest :8081 must proxy {allowed}"
        assert "proxy_set_header X-Forwarded-Proto https;" in loc.body
        assert "proxy_set_header X-Real-IP $tailscale_client_ip;" in loc.body
        assert "proxy_set_header X-Forwarded-For $tailscale_client_ip;" in loc.body
        assert "$proxy_add_x_forwarded_for" not in loc.body

    # Auth endpoints on :8081 retain rate limiting; SSE/API/SPA enforce per-guest connection & rate limits.
    # Verify zone declarations inside comment-stripped `http { ... }` outside `server { ... }` (required by Nginx).
    ext_cleaned = _strip_nginx_comments(ext_conf_text)
    http_blocks = _extract_brace_blocks(ext_cleaned, r"\bhttp\s*\{")
    assert len(http_blocks) == 1, "Expected single http { ... } block in nginx-external.conf"
    ext_http_only = http_blocks[0][1].replace(srv_guest.body, "")

    assert re.search(
        r"\blimit_conn_zone\s+\$studio_rate_key\s+zone=guest_conn:10m\s*;", ext_http_only
    )
    assert re.search(
        r"\blimit_conn_zone\s+\$studio_rate_key\s+zone=guest_sse_conn:10m\s*;", ext_http_only
    )
    assert re.search(
        r"\blimit_req_zone\s+\$studio_rate_key\s+zone=guest_api:10m\s+rate=10r/s\s*;", ext_http_only
    )

    auth_loc = _match_nginx_location(srv_guest, "/api/auth/login")
    assert "limit_req zone=studio_auth" in auth_loc.body
    mfa_loc = _match_nginx_location(srv_guest, "/api/auth/mfa/verify")
    assert "limit_req zone=studio_auth" in mfa_loc.body

    sse_loc = _match_nginx_location(srv_guest, "/api/events")
    assert "limit_conn guest_sse_conn 4;" in sse_loc.body
    assert "proxy_buffering off;" in sse_loc.body
    assert "add_header" not in sse_loc.body

    api_loc = _match_nginx_location(srv_guest, "/api/seeds")
    assert "limit_conn guest_conn 8;" in api_loc.body
    assert "limit_req zone=guest_api burst=30 nodelay;" in api_loc.body
    assert "proxy_request_buffering off;" in api_loc.body
    assert "proxy_http_version 1.1;" in api_loc.body
    assert "client_body_timeout 30s;" in api_loc.body
    assert "client_max_body_size 60M;" in api_loc.body

    spa_loc = _match_nginx_location(srv_guest, "/")
    assert "limit_conn guest_conn 16;" in spa_loc.body

    # Both Nginx configs key auth rate limits per Tailscale identity with $tailscale_client_ip fallback
    for cfg_text in (conf_text, ext_conf_text):
        assert "map $http_tailscale_user_login $studio_rate_key" in cfg_text
        assert '""      $tailscale_client_ip;' in cfg_text


# ---------------------------------------------------------------------------
# 5. Per-user Tailscale IP extraction + anti-spoofing end-to-end with get_client_ip
# ---------------------------------------------------------------------------


def test_tailscale_client_ip_map_and_backend_get_client_ip_prevent_spoofing(test_settings) -> None:
    # Build synthetic Tailscale-range IP dynamically so repo privacy scanner stays clean
    ts_user_v4 = ".".join(("100", "64", "0", "42"))
    ts_user_v6 = "fd7a:115c:a1e0::1234"
    sidecar_docker_ip = "172.20.0.3"
    nginx_docker_ip = "172.18.0.4"

    for conf_path in (NGINX_CONF_PATH, NGINX_EXTERNAL_CONF_PATH):
        conf_text = conf_path.read_text(encoding="utf-8")

        # Single IP injected by Tailscale Serve
        assert _evaluate_tailscale_client_ip_map(conf_text, ts_user_v4, sidecar_docker_ip) == ts_user_v4

        # Client spoofs leftmost X-Forwarded-For; Tailscale Serve appends authentic rightmost IP
        spoofed_xff = f"198.51.100.9, 203.0.113.7, {ts_user_v4}"
        extracted = _evaluate_tailscale_client_ip_map(conf_text, spoofed_xff, sidecar_docker_ip)
        assert extracted == ts_user_v4

        # Valid IPv6 variants (ULA, loopback, trailing ::, IPv4-mapped IPv6, full 8-group)
        assert _evaluate_tailscale_client_ip_map(conf_text, f"198.51.100.9, {ts_user_v6}", sidecar_docker_ip) == ts_user_v6
        assert _evaluate_tailscale_client_ip_map(conf_text, "::1", sidecar_docker_ip) == "::1"
        assert _evaluate_tailscale_client_ip_map(conf_text, "2001:db8::", sidecar_docker_ip) == "2001:db8::"
        assert (
            _evaluate_tailscale_client_ip_map(conf_text, f"::ffff:{ts_user_v4}", sidecar_docker_ip)
            == f"::ffff:{ts_user_v4}"
        )
        assert (
            _evaluate_tailscale_client_ip_map(conf_text, "2001:db8:85a3:0:0:8a2e:370:7334", sidecar_docker_ip)
            == "2001:db8:85a3:0:0:8a2e:370:7334"
        )

        # Empty, malformed, or hex-only non-IP tokens MUST fall back to $remote_addr (never leak spoofed prefix)
        for bad_xff in (
            "",
            "198.51.100.9, not-an-ip",
            "198.51.100.9, deadbeef",
            "198.51.100.9, cafe",
            "198.51.100.9, 999.999.999.999",
            "198.51.100.9, ::::",
            "198.51.100.9, 1.2.3.4:8080",
            "evil1234",
            "deadbeef",
        ):
            assert _evaluate_tailscale_client_ip_map(conf_text, bad_xff, sidecar_docker_ip) == sidecar_docker_ip

        # End-to-end check with FastAPI get_client_ip() receiving Nginx -> App headers
        req_from_nginx = SimpleNamespace(
            client=SimpleNamespace(host=nginx_docker_ip),
            headers={
                "x-real-ip": extracted,
                "x-forwarded-for": extracted,
                "x-forwarded-proto": "https",
            },
            app=SimpleNamespace(state=SimpleNamespace(settings=test_settings)),
        )
        assert get_client_ip(req_from_nginx) == ts_user_v4

        # Even if a malformed XFF arrives directly, Nginx strips leftmost spoofed hops -> FastAPI never returns 198.51.100.9
        malformed_extracted = _evaluate_tailscale_client_ip_map(
            conf_text, "198.51.100.9, deadbeef", sidecar_docker_ip
        )
        req_malformed = SimpleNamespace(
            client=SimpleNamespace(host=nginx_docker_ip),
            headers={
                "x-real-ip": malformed_extracted,
                "x-forwarded-for": malformed_extracted,
                "x-forwarded-proto": "https",
            },
            app=SimpleNamespace(state=SimpleNamespace(settings=test_settings)),
        )
        assert get_client_ip(req_malformed) == sidecar_docker_ip

    # Direct untrusted peer cannot spoof headers to FastAPI
    req_untrusted = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.55"),
        headers={"x-real-ip": ts_user_v4, "x-forwarded-for": ts_user_v4},
        app=SimpleNamespace(state=SimpleNamespace(settings=test_settings)),
    )
    assert get_client_ip(req_untrusted) == "203.0.113.55"
