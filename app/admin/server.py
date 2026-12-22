"""
EzySpeechTranslate Admin Server (HTTPS Version)
Serves the admin HTML interface securely with eventlet SSL

Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu)

This file is part of EzySpeech.

EzySpeech is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option)
any later version. Two additional terms apply under section 7: the author
attribution in the about dialog must be preserved, and no trademark rights
are granted. See LICENSE and TRADEMARK.md.

EzySpeech is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
details.
"""

import os

# Under eventlet (EZY_CONCURRENCY unset or "eventlet"; see
# app/core/concurrency.py), patched before anything else is imported.
# The real select module first. On macOS eventlet's hub is kqueue, and
# patching before select has been imported leaves it two copies of the module
# whose kevent types do not match: the server dies at its first accept.
# Before anything that opens a socket. The console's proxy calls to the user
# server use requests, and unpatched they hold the whole admin server until
# they return: one slow call and every other tab, page and asset waits on it.
# (Under threading each call has a thread of its own, so they do not.)
if (os.environ.get('EZY_CONCURRENCY') or 'eventlet').strip().lower() == 'eventlet':
    import select  # noqa: F401
    import eventlet
    eventlet.monkey_patch()

import sys
import yaml
import logging
import hashlib
import hmac
import jwt
import re
import threading
import time
import requests
from datetime import datetime, timedelta
from functools import wraps
from collections import defaultdict

# ──────────────────────────────────────────
# Path Setup (BEFORE any app imports)
# ──────────────────────────────────────────
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# Add base directory to sys.path for module imports
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# OEM Configuration - with fallback for direct script execution
try:
    # Try relative import (works when imported as module)
    from .oem_manager import init_oem_config, favicon_from_oem
except ImportError:
    # Fallback for direct script execution
    from app.oem_manager import init_oem_config, favicon_from_oem

# Now import Flask and other app modules
from flask import Flask, render_template, jsonify, redirect, url_for, request, session, Response
from flask_cors import CORS
from flask_socketio import SocketIO
from app.core import concurrency
CONFIG_DIR = os.path.join(BASE_DIR, "config")
SSL_DIR = os.path.join(CONFIG_DIR, "ssl")
LOGS_DIR = os.path.join(BASE_DIR, "logs")

TEMPLATE_DIR = os.path.join(APP_DIR, "templates")
STATIC_DIR = os.path.join(APP_DIR, "static")

# Ensure working directory is project root
os.chdir(BASE_DIR)

# Ensure logs directory exists
os.makedirs(LOGS_DIR, exist_ok=True)

# ──────────────────────────────────────────
# Logging Setup
# ──────────────────────────────────────────
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

# Security logger
security_logger = logging.getLogger("security")
security_handler = logging.FileHandler(os.path.join(LOGS_DIR, "security.log"))
security_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
)
security_logger.addHandler(security_handler)
security_logger.setLevel(logging.INFO)

# ──────────────────────────────────────────
# Configuration (shared loader)
# ──────────────────────────────────────────
sys.path.insert(0, BASE_DIR)
from app.core.config import get_config, config_loader, ensure_runtime_secret  # noqa: E402

# ──────────────────────────────────────────
# Security Configuration
# ──────────────────────────────────────────
# The demo always asks for its password: its settings cannot turn that off.
from app.core import edition as _edition_for_auth  # noqa: E402
AUTH_ENABLED = _edition_for_auth.DEMO or get_config("authentication", "enabled", default=True)
ADMIN_USERNAME = get_config("authentication", "admin_username", default="admin")
# A PBKDF2 verifier, never the password: see secure_loader.py. There is no
# default; with none set, nobody signs in.
ADMIN_VERIFIER = get_config("authentication", "admin_password_hash", default=None)
# The demo's sign-in page says how to sign in, while the password is still the
# demo's own (docker/init.py); one that somebody set is never shown. Worked
# out once: setting a password restarts the servers.
from app.auth.passwords import check_verifier, client_hash  # noqa: E402
DEMO_SIGN_IN = None
if _edition_for_auth.DEMO and ADMIN_VERIFIER and check_verifier(client_hash("admin"), ADMIN_VERIFIER):
    DEMO_SIGN_IN = {"username": ADMIN_USERNAME, "password": "admin"}
# Resolve the JWT secret: if missing or a known insecure default, a strong
# secret is generated and persisted to secrets.key (shared with the user
# server). Existing configured secrets are used unchanged.
JWT_SECRET = ensure_runtime_secret("jwt_secret", ("authentication", "jwt_secret"))
SESSION_TIMEOUT = get_config("authentication", "session_timeout", default=7200)

logger.info("='='='= INITIALIZATION START ='='='=")
logger.info(f"AUTH_ENABLED: {AUTH_ENABLED}")
logger.debug(f"ADMIN_USERNAME: {ADMIN_USERNAME}")
# NOTE: Do NOT log password values, lengths, or secrets at any level above DEBUG.
logger.debug("Admin credentials loaded: %s", "yes" if ADMIN_VERIFIER else "NO")

if not ADMIN_VERIFIER:
    logger.critical("No admin password is set, so nobody can sign in. Set one with "
                    "python -m app.auth.set_password  (in Docker: ezyspeech password).")

if JWT_SECRET in ("change-this-secret", "", None):
    logger.critical("JWT_SECRET is using an insecure default value — tokens can be forged!")
else:
    logger.info("JWT_SECRET resolved (configured or auto-generated)")

# Protocol configuration (HTTP/HTTPS)
USE_HTTPS = get_config("admin_server", "use_https", default=True)

# ──────────────────────────────────────────
# Security Storage (In-Memory)
# ──────────────────────────────────────────
login_attempts = defaultdict(lambda: {"count": 0, "timestamp": 0})
blocked_ips = {}
request_history = defaultdict(list)
websocket_connections = defaultdict(int)
# The four above, each read and then changed (a count, then a block), under
# this lock: green under eventlet, and what keeps two attempts at once from
# being counted as one on real threads (docs/EVENTLET_MIGRATION.md).
_security_lock = threading.RLock()

# ──────────────────────────────────────────
# Flask App
# ──────────────────────────────────────────
from app.core.static_version import make_static_url
from app.core.compress import install as install_compression

app = Flask(__name__, static_folder=STATIC_DIR, template_folder=TEMPLATE_DIR)
# Templates address static files through static_url(), which appends a hash of
# the file's contents so a changed stylesheet is never served from cache.
app.jinja_env.globals["static_url"] = make_static_url(STATIC_DIR)
from app.core.version import VERSION as APP_VERSION  # noqa: E402
app.jinja_env.globals["app_version"] = APP_VERSION
from app.core import edition as _edition  # noqa: E402
app.jinja_env.globals["edition"] = _edition.EDITION
if _edition.DEMO:
    from app import demo as _demo  # noqa: E402
    app.jinja_env.globals["demo_lines"] = _demo.lines()
# First, so its hook runs last: what goes out is compressed after every
# other hook has had its say about the headers.
install_compression(app)
app.config['SECRET_KEY'] = ensure_runtime_secret("server_secret_key", ("server", "secret_key"))

CORS(app, origins=get_config("advanced", "security", "cors_origins", default="*"))

# Initialize OEM Configuration
try:
    init_oem_config(app, get_config)
    logger.info("OEM configuration initialized successfully")
except Exception as e:
    logger.warning(f"OEM configuration initialization failed: {e}")

_admin_cors_origins = get_config("advanced", "security", "cors_origins", default="*")
socketio = SocketIO(app, cors_allowed_origins=_admin_cors_origins)

# ──────────────────────────────────────────
# Server Settings
# ──────────────────────────────────────────
ADMIN_PORT = get_config("admin_server", "port", default=5001)
# A server for the network, by design (bandit B104)
ADMIN_HOST = get_config("admin_server", "host", default="0.0.0.0")  # nosec B104
MAIN_SERVER_PORT = get_config("server", "port", default=1915)
# As above (bandit B104)
MAIN_SERVER_HOST = get_config("server", "host", default="0.0.0.0")  # nosec B104

# ──────────────────────────────────────────
# Security Settings
# ──────────────────────────────────────────
MAX_LOGIN_ATTEMPTS = get_config("advanced", "security", "max_login_attempts", default=10)
LOCKOUT_DURATION = get_config("advanced", "security", "block_duration_minutes", default=60) * 60  # Convert to seconds
MAX_REQUESTS_PER_MINUTE = get_config("advanced", "security", "max_requests_per_minute", default=60)
RATE_LIMIT_ENABLED = get_config("advanced", "security", "rate_limit_enabled", default=True)
MAX_WS_CONNECTIONS = get_config("advanced", "security", "max_ws_connections", default=5)

# ──────────────────────────────────────────
# Security Helper Functions
# ──────────────────────────────────────────
def get_client_ip():
    """Get real client IP (handles proxies)"""
    if request.headers.get('X-Forwarded-For'):
        return request.headers.get('X-Forwarded-For').split(',')[0].strip()
    return request.remote_addr

# Shared helpers from app.auth
from app.auth.passwords import verify as verify_password  # noqa: E402
from app.auth import (  # noqa: E402
    sanitize_html as sanitize_input,
    validate_path,
    encode_jwt as _encode_jwt,
    decode_jwt as _decode_jwt,
)


def is_ip_blocked(ip):
    """Check if IP is currently blocked"""
    with _security_lock:
        until = blocked_ips.get(ip)
        if until is None:
            return False
        if time.time() < until:
            return True
        blocked_ips.pop(ip, None)
        return False

def block_ip(ip, duration=LOCKOUT_DURATION):
    """Block an IP for specified duration"""
    with _security_lock:
        blocked_ips[ip] = time.time() + duration
    security_logger.warning(f"IP blocked: {ip} for {duration}s")

def check_login_attempts(ip):
    """Record a FAILED login attempt and check if the IP should be blocked.

    Uses a sliding window keyed on the timestamp of the *first* attempt in the
    current window (not the last), so slow brute-force attacks cannot reset the
    counter by simply waiting between batches.
    Only call this for failed logins — successes reset the counter instead.
    """
    current_time = time.time()
    with _security_lock:
        data = login_attempts[ip]

        # If more than 60 s have elapsed since the FIRST attempt in the window,
        # start a fresh window.  Do NOT update timestamp on every attempt.
        if current_time - data["timestamp"] > 60:
            login_attempts[ip] = {"count": 0, "timestamp": current_time}

        login_attempts[ip]["count"] += 1
        # Intentionally omit: login_attempts[ip]["timestamp"] = current_time
        # Keeping timestamp at window-start prevents the sliding-window bypass.

        # Block if exceeded max attempts within the window
        if login_attempts[ip]["count"] < MAX_LOGIN_ATTEMPTS:
            return True
    block_ip(ip)
    return False

def check_rate_limit(ip):
    """Check API rate limiting"""
    if not RATE_LIMIT_ENABLED:
        return True

    current_time = time.time()
    with _security_lock:
        # Clean old requests (older than 1 minute)
        request_history[ip] = [
            timestamp for timestamp in request_history[ip]
            if current_time - timestamp < 60
        ]

        # Check if exceeded limit
        if len(request_history[ip]) >= MAX_REQUESTS_PER_MINUTE:
            return False

        request_history[ip].append(current_time)
        return True

def generate_token(username):
    """Generate JWT token for the admin session."""
    return _encode_jwt({'username': username}, JWT_SECRET, exp_seconds=SESSION_TIMEOUT)


def verify_token(token):
    """Verify a JWT token; returns the payload or None."""
    return _decode_jwt(token, JWT_SECRET)

# ──────────────────────────────────────────
# Security Decorators
# ──────────────────────────────────────────
def require_auth(f):
    """Decorator to require authentication"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not AUTH_ENABLED:
            return f(*args, **kwargs)

        # Check for token in header or session
        token = request.headers.get('Authorization')
        if token and token.startswith('Bearer '):
            token = token[7:]
            payload = verify_token(token)
            # A valid signature is not enough: the token must belong to the
            # admin account. Both servers share the JWT secret, so without this
            # check a non-admin token issued by the user server would be
            # accepted here.
            if payload and payload.get('username') == ADMIN_USERNAME:
                return f(*args, **kwargs)

        # Check session
        if 'authenticated' in session and session['authenticated']:
            return f(*args, **kwargs)

        return jsonify({"error": "Authentication required"}), 401

    return decorated_function

def require_admin_auth(f):
    """Decorator to require admin authentication via session"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not AUTH_ENABLED:
            return f(*args, **kwargs)

        # Check session authentication
        # If user has logged in successfully, session['authenticated'] will be True
        if 'authenticated' in session and session['authenticated']:
            return f(*args, **kwargs)

        # Not authenticated
        logger.warning(f"Unauthorized access attempt to admin endpoint from {get_client_ip()}")
        return jsonify({"error": "Admin authentication required", "success": False}), 401

    return decorated_function

def rate_limit_check(f):
    """Decorator for rate limiting"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        ip = get_client_ip()

        # Check if IP is blocked
        if is_ip_blocked(ip):
            security_logger.warning(f"Blocked IP attempted access: {ip}")
            return jsonify({"error": "IP temporarily blocked"}), 403

        # Check rate limit
        if not check_rate_limit(ip):
            security_logger.warning(f"Rate limit exceeded: {ip}")
            return jsonify({"error": "Rate limit exceeded"}), 429

        return f(*args, **kwargs)

    return decorated_function

# ──────────────────────────────────────────
# Cache Control Middleware (prevent browser caching of JS/CSS)
# ──────────────────────────────────────────
@app.after_request
def set_cache_headers(response):
    """Set proper cache headers for static and dynamic content and CSP"""
    # Disable caching for HTML pages (always fetch fresh version)
    if response.content_type and 'text/html' in response.content_type:
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, public, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    
    # Disable caching for API responses
    elif request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, public, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    
    # For static files (JS, CSS, images), allow short-term caching but always validate
    elif request.path.startswith('/static/'):
        # Browser can cache these for 1 hour, but MUST revalidate with server
        response.headers['Cache-Control'] = 'public, max-age=3600, must-revalidate'
        # Files carry their own ETag. This used to call set_etag() with no tag,
        # which raises, so a missing file was answered with a 500, not a 404.
        if response.status_code == 200 and not response.headers.get('ETag'):
            response.add_etag()
    
    # ✅ Add dynamic CSP header that includes external URL if configured
    if 'Content-Security-Policy' not in response.headers:
        external_url = get_config('server', 'external_url', default='')
        
        # Build connect-src with local and external URLs
        connect_src_list = ["'self'", "http://localhost:*", "http://127.0.0.1:*", 
                           "ws://localhost:*", "ws://127.0.0.1:*",
                           "https://cdnjs.cloudflare.com", "https://fonts.googleapis.com", 
                           "https://fonts.gstatic.com"]
        
        # Add external URL if configured (for CF Tunnel or reverse proxy)
        if external_url:
            # Add both https:// and wss:// versions
            if external_url.startswith('https://'):
                external_host = external_url.replace('https://', '')
                connect_src_list.append(f"https://{external_host}")
                connect_src_list.append(f"wss://{external_host}")
            elif external_url.startswith('http://'):
                external_host = external_url.replace('http://', '')
                connect_src_list.append(f"http://{external_host}")
                connect_src_list.append(f"ws://{external_host}")
        
        # The listener server on the host this page was opened at: a console
        # opened on another computer, by the server's address or name, talks
        # to it there. Only a plain host name or address is taken from the
        # request, so nothing else can be written into the header.
        page_host = request.host.rsplit(':', 1)[0] if not request.host.startswith('[') \
            else request.host[:request.host.find(']') + 1]
        if re.fullmatch(r'[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\]', page_host or ''):
            for scheme in ('http', 'https', 'ws', 'wss'):
                connect_src_list.append(f"{scheme}://{page_host}:{MAIN_SERVER_PORT}")

        connect_src = ' '.join(connect_src_list)
        
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://static.cloudflareinsights.com; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
            "media-src 'self' blob:; "
            f"connect-src {connect_src}; "
            "img-src 'self' data:; "
            "font-src 'self' data: https://cdnjs.cloudflare.com https://fonts.gstatic.com"
        )
    
    return response

# ──────────────────────────────────────────
# Routes
# ──────────────────────────────────────────
@app.route("/")
def index():
    """Redirect root to login page"""
    return redirect(url_for('login_page'))

@app.route("/login")
def login_page():
    """Serve login page"""
    return render_template("login.html", demo_sign_in=DEMO_SIGN_IN)

@app.route("/admin")
def admin_page():
    """Serve admin dashboard page"""
    return render_template("admin.html")

@app.route("/config")
def config_page():
    """Serve the settings page. Like the dashboard, the page itself is public
    and config.js sends the browser back to /login without a token; every
    setting it reads or writes goes through an endpoint that requires one."""
    return render_template("config.html")

@app.route("/api/login", methods=["POST"])
@rate_limit_check
def login():
    """Login endpoint with security checks"""
    ip = get_client_ip()

    # Check if IP is blocked
    if is_ip_blocked(ip):
        security_logger.warning(f"Login attempt from blocked IP: {ip}")
        return jsonify({"error": "Too many failed attempts. Try again later."}), 403

    # Get request data
    try:
        data = request.get_json()
    except Exception as e:
        security_logger.error(f"Failed to parse JSON from login request: {e}")
        return jsonify({"error": "Invalid request format"}), 400
    
    if not data:
        security_logger.error(f"No JSON data in login request from {ip}")
        return jsonify({"error": "Missing request body"}), 400
        
    username = sanitize_input(data.get("username", ""))
    # Accept client-side pre-hashed password (SHA-256 hex) only
    # Plaintext 'password' field is intentionally no longer accepted
    password_hash = data.get("password_hash", "")

    if not username or not password_hash or len(password_hash) != 64:
        security_logger.warning(f"Login attempt with missing or malformed credentials from {ip}")
        # Count malformed requests as failed attempts
        if not check_login_attempts(ip):
            return jsonify({"error": "Too many failed attempts. Try again later."}), 403
        return jsonify({"error": "Invalid credentials"}), 401

    security_logger.debug("Login attempt - username received")

    # The browser sends sha256(password), checked against the PBKDF2 verifier.
    username_ok = hmac.compare_digest(str(username), str(ADMIN_USERNAME))
    password_ok = verify_password(password_hash, ADMIN_VERIFIER)
    if username_ok and password_ok:
        # Reset login attempts on successful login
        with _security_lock:
            login_attempts.pop(ip, None)

        # Generate JWT token
        token = generate_token(username)

        # Set session to mark as authenticated
        session['authenticated'] = True
        session['username'] = username
        session['token'] = token
        session.permanent = True

        security_logger.info(f"Successful login: {username} from {ip}")
        return jsonify({
            "success": True,
            "token": token,
            "username": username
        })

    # Failed login — record the attempt AFTER verifying it failed
    security_logger.warning(f"Failed login attempt for user '{username}' from {ip}")
    if not check_login_attempts(ip):
        return jsonify({"error": "Too many failed attempts. Try again later."}), 403
    return jsonify({"error": "Invalid credentials"}), 401

@app.route("/api/logout", methods=["POST"])
def logout():
    """Logout endpoint"""
    session.clear()
    return jsonify({"success": True})

@app.route("/api/debug/config", methods=["GET"])
@require_admin_auth
def debug_config():
    """Debug endpoint — requires admin authentication."""
    return jsonify({
        "admin_username": ADMIN_USERNAME,
        "admin_password_loaded": bool(ADMIN_VERIFIER),
        "jwt_secret_loaded": bool(JWT_SECRET),
        "auth_enabled": AUTH_ENABLED,
        "config_source": "secure_loader"
    })

@app.route("/api/debug/login-info")
@require_admin_auth
def debug_login_info():
    """Debug endpoint — requires admin authentication."""
    return jsonify({
        "status": "ok",
        "admin_password_configured": bool(ADMIN_VERIFIER),
        "auth_enabled": AUTH_ENABLED,
    })

@app.route("/api/config")
def get_admin_config():
    """API endpoint to get server configuration"""
    # Check if external URL is configured (e.g., CF Tunnel)
    external_url = get_config("server", "external_url", default=None)
    
    # Determine protocol for user server
    user_server_https = get_config("server", "use_https", default=True)
    user_server_protocol = "https" if user_server_https else "http"
    
    if external_url:
        # Use external URL as-is (already includes protocol and domain)
        return jsonify({
            "mainServerUrl": external_url,
            "mainServerPort": MAIN_SERVER_PORT,
            "mainServerProtocol": user_server_protocol,
            "adminPort": ADMIN_PORT
        })
    else:
        # No URL: the console builds one from the address it was opened at,
        # with this port and protocol. This used to send localhost, which is
        # only right when the console is open on the server itself; from any
        # other machine the console went looking for the transcript server on
        # the operator's own laptop and never connected.
        return jsonify({
            "mainServerUrl": None,
            "mainServerPort": MAIN_SERVER_PORT,
            "mainServerProtocol": user_server_protocol,
            "adminPort": ADMIN_PORT
        })

@app.route('/favicon.ico', methods=['GET'])
def favicon():
    """The tab icon.

    This used to answer 204 to keep 404s out of the log, which worked and left
    every page in the app without an icon, the projection screen included.
    A configured file is redirected to; otherwise the brand icon is drawn, so a
    tab has something in it out of the box.
    """
    kind, value = favicon_from_oem(app.config.get('OEM'))
    if kind == 'path':
        return redirect(value, code=302)
    return Response(value, mimetype='image/svg+xml',
                    headers={'Cache-Control': 'public, max-age=86400'})

@app.route("/api/oem-config")
def get_oem_config_admin():
    """Get OEM configuration for frontend"""
    return jsonify(app.config.get('OEM', {}))

# ──────────────────────────────────────────
# Rooms & Glossary proxy (forward to user server with admin's JWT)
# ──────────────────────────────────────────
def _user_server_url() -> str:
    user_server_port = get_config('server', 'port', default=1915)
    # In the scheme it really serves. This was always http, so with HTTPS on
    # every room and glossary action reached a TLS port speaking plain HTTP
    # and failed. Certificate checks are off for this hop (verify=False on the
    # calls): it never leaves the machine, and the certificate is often
    # self-signed.
    scheme = 'https' if get_config('server', 'use_https', default=False) else 'http'
    return f'{scheme}://localhost:{user_server_port}'


def _proxy_to_user(method: str, path: str, *, params=None, json_body=None, timeout=10):
    """Forward a request to the user server using the admin's JWT token."""
    token = session.get('token')
    headers = {}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    url = f'{_user_server_url()}{path}'
    try:
        resp = requests.request(
            method, url,
            params=params, json=json_body, headers=headers,
            timeout=timeout, verify=False,
        )
        # Forward status + JSON body if possible
        try:
            return jsonify(resp.json()), resp.status_code
        except Exception:
            return (resp.text, resp.status_code, {'Content-Type': resp.headers.get('Content-Type', 'text/plain')})
    except Exception as exc:
        logger.error(f"Proxy error {method} {path}: {exc}")
        return jsonify({'success': False, 'error': str(exc)}), 502


@app.route("/api/rooms", methods=["GET"])
@require_auth
@rate_limit_check
def proxy_list_rooms():
    return _proxy_to_user('GET', '/api/rooms')


@app.route("/api/rooms", methods=["POST"])
@require_auth
@rate_limit_check
def proxy_create_room():
    return _proxy_to_user('POST', '/api/rooms', json_body=request.get_json(silent=True))


@app.route("/api/rooms/<room_id>", methods=["DELETE"])
@require_auth
@rate_limit_check
def proxy_delete_room(room_id):
    return _proxy_to_user('DELETE', f'/api/rooms/{room_id}')


@app.route("/api/glossary", methods=["GET"])
@require_auth
@rate_limit_check
def proxy_list_glossary():
    return _proxy_to_user('GET', '/api/glossary', params=request.args.to_dict())


@app.route("/api/glossary", methods=["POST"])
@require_auth
@rate_limit_check
def proxy_add_glossary():
    return _proxy_to_user('POST', '/api/glossary', json_body=request.get_json(silent=True))


@app.route("/api/glossary/<int:entry_id>", methods=["PUT"])
@require_auth
@rate_limit_check
def proxy_update_glossary(entry_id):
    return _proxy_to_user('PUT', f'/api/glossary/{entry_id}', json_body=request.get_json(silent=True))


@app.route("/api/glossary/<int:entry_id>", methods=["DELETE"])
@require_auth
@rate_limit_check
def proxy_delete_glossary(entry_id):
    return _proxy_to_user('DELETE', f'/api/glossary/{entry_id}')


# ── Recording lock (per-room) ─────────────────────────────────────
@app.route("/api/transcripts", methods=["GET"])
@require_auth
@rate_limit_check
def proxy_list_transcripts():
    return _proxy_to_user('GET', '/api/transcripts')


@app.route("/api/transcripts/<room_id>/<day>", methods=["DELETE"])
@require_auth
@rate_limit_check
def proxy_delete_transcript(room_id, day):
    return _proxy_to_user('DELETE', f'/api/transcripts/{room_id}/{day}')


@app.route("/api/recording/state", methods=["GET"])
@require_auth
@rate_limit_check
def proxy_get_recording_state():
    return _proxy_to_user('GET', '/api/recording/state', params=request.args.to_dict())


@app.route("/api/recording/acquire", methods=["POST"])
@require_auth
@rate_limit_check
def proxy_acquire_recording():
    return _proxy_to_user('POST', '/api/recording/acquire', json_body=request.get_json(silent=True))


@app.route("/api/recording/release", methods=["POST"])
@require_auth
@rate_limit_check
def proxy_release_recording():
    return _proxy_to_user('POST', '/api/recording/release', json_body=request.get_json(silent=True))


# ── Editable config.yaml ──────────────────────────────────────────
@app.route("/api/config/raw", methods=["GET"])
@require_auth
@rate_limit_check
def proxy_get_raw_config():
    return _proxy_to_user('GET', '/api/config/raw')


@app.route("/api/config/raw", methods=["POST"])
@require_auth
@rate_limit_check
def proxy_save_raw_config():
    return _proxy_to_user('POST', '/api/config/raw', json_body=request.get_json(silent=True))


# ── config.yaml, field by field, for the settings page ────────────
@app.route("/api/config/fields", methods=["GET"])
@require_auth
@rate_limit_check
def proxy_get_config_fields():
    return _proxy_to_user('GET', '/api/config/fields')


@app.route("/api/config/fields", methods=["POST"])
@require_auth
@rate_limit_check
def proxy_save_config_fields():
    return _proxy_to_user('POST', '/api/config/fields', json_body=request.get_json(silent=True))


@app.route("/api/protected-endpoint")
@require_auth
@rate_limit_check
def protected_endpoint():
    """Example protected endpoint"""
    return jsonify({"message": "Access granted"})

# ── is there a newer release? ────────────────────────────────────────────────
# Asked of GitHub at most every six hours (half an hour after a failure), and
# only while someone is signed in to look; features.update_check: false stops it.
_RELEASES = "https://api.github.com/repos/gahingwoo/ezy_speech_translate/releases/latest"
_update_seen = {"at": 0.0, "ttl": 0, "latest": None, "url": None}


def _version_key(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3])


@app.route("/api/update-info")
@require_auth
def update_info():
    if not get_config("features", "update_check", default=True):
        return {"enabled": False, "current": APP_VERSION}
    now = time.time()
    if now - _update_seen["at"] > _update_seen["ttl"]:
        try:
            r = requests.get(_RELEASES, timeout=5, headers={"Accept": "application/vnd.github+json"})
            r.raise_for_status()
            found = r.json()
            _update_seen.update(latest=str(found.get("tag_name", "")).lstrip("v") or None,
                                url=found.get("html_url"), ttl=6 * 3600)
        except (requests.RequestException, ValueError) as exc:
            logger.info(f"Could not ask GitHub for the latest release: {exc}")
            _update_seen["ttl"] = 1800
        _update_seen["at"] = now
    latest = _update_seen["latest"]
    return {
        "enabled": True, "current": APP_VERSION, "latest": latest, "url": _update_seen["url"],
        "available": bool(latest) and _version_key(latest) > _version_key(APP_VERSION),
    }


@app.route("/health")
def health():
    """Health check endpoint"""
    return {"status": "healthy", "service": "admin-frontend", "version": APP_VERSION,
            "concurrency": concurrency.MODE}, 200

@app.errorhandler(404)
def not_found(error):
    """Handle 404 errors"""
    ip = get_client_ip()
    security_logger.info(f"404 error from {ip}: {request.path}")
    return {"error": "Not found"}, 404

@app.errorhandler(500)
def internal_error(error):
    """Handle 500 errors"""
    ip = get_client_ip()
    security_logger.error(f"500 error from {ip}: {error}")
    return {"error": "Internal server error"}, 500

# ──────────────────────────────────────────
# WebSocket Security
# ──────────────────────────────────────────
@socketio.on('connect')
def handle_connect(auth):
    """Handle WebSocket connection with rate limiting"""
    ip = get_client_ip()

    # Check if IP is blocked
    if is_ip_blocked(ip):
        security_logger.warning(f"Blocked IP attempted WebSocket connection: {ip}")
        return False

    # Check WebSocket connection limit
    with _security_lock:
        if websocket_connections[ip] >= MAX_WS_CONNECTIONS:
            full = True
        else:
            full = False
            websocket_connections[ip] += 1
            total = websocket_connections[ip]
    if full:
        security_logger.warning(f"Too many WebSocket connections from {ip}")
        return False
    security_logger.info(f"WebSocket connected: {ip} (total: {total})")

@socketio.on('disconnect')
def handle_disconnect():
    """Handle WebSocket disconnection"""
    ip = get_client_ip()
    with _security_lock:
        if websocket_connections[ip] > 0:
            websocket_connections[ip] -= 1
    security_logger.info(f"WebSocket disconnected: {ip}")

# ──────────────────────────────────────────
# Request Logging Middleware
# ──────────────────────────────────────────
@app.before_request
def log_request():
    """Log suspicious request patterns for security monitoring.
    Only inspects path and query string — NOT the body — to avoid consuming
    the stream before the route handler can read it.
    """
    ip = get_client_ip()

    suspicious_patterns = ['..', '<script>', 'drop table', 'select *', 'union select']
    # Inspect only URL-visible parts; do NOT call request.get_data()
    request_str = (request.path + '?' + request.query_string.decode('utf-8', 'replace')).lower()

    for pattern in suspicious_patterns:
        if pattern in request_str:
            security_logger.warning(
                f"Suspicious request from {ip}: {request.method} {request.path}"
            )
            break

# ──────────────────────────────────────────
# Main Entry
# ──────────────────────────────────────────
if __name__ == "__main__":
    logger.info("Starting EzySpeechTranslate Admin Server...")
    logger.info(f"Protocol: {'HTTPS' if USE_HTTPS else 'HTTP'}")
    logger.info(f"Security logging: logs/security.log")
    
    protocol = "https" if USE_HTTPS else "http"
    logger.info(f"Login Page: {protocol}://{ADMIN_HOST}:{ADMIN_PORT}/login")
    logger.info(f"Admin Interface: {protocol}://{ADMIN_HOST}:{ADMIN_PORT}/admin")
    
    # Check for external URL configuration
    external_url = get_config("server", "external_url", default=None)
    if external_url:
        logger.info(f"User Server (external): {external_url}")
        logger.info("Using CF Tunnel or reverse proxy configuration")
    else:
        logger.info(f"User Client expected at: {protocol}://{ADMIN_HOST}:{MAIN_SERVER_PORT}")

    try:
        if USE_HTTPS:
            cert_file = os.path.join(SSL_DIR, "cert.pem")
            key_file = os.path.join(SSL_DIR, "key.pem")

            if not (os.path.exists(cert_file) and os.path.exists(key_file)):
                logger.error(f"SSL certificate or key missing in {SSL_DIR}")
                print("\nGenerate with:\n")
                print(f"cd {SSL_DIR}")
                print("openssl req -x509 -newkey rsa:4096 -keyout key.pem -out cert.pem -days 365 -nodes")
                exit(1)

        else:
            cert_file = key_file = None
        concurrency.serve(app, ADMIN_HOST, ADMIN_PORT, certfile=cert_file, keyfile=key_file)

    except PermissionError:
        logger.error(f"Permission denied on port {ADMIN_PORT}. Use port >1024 or run with sudo.")
    except OSError as e:
        logger.error(f"Failed to bind to port {ADMIN_PORT}: {e}")
    except Exception as e:
        logger.error(f"Server failed to start: {e}")