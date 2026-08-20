from flask import Blueprint, request, jsonify
import asyncio
from datetime import datetime, timezone
import logging
import hmac
import os
import aiohttp
import requests
import time

from .utils.protobuf_utils import encode_uid, decode_info, create_protobuf
from .utils.crypto_utils import encrypt_aes
from .token_manager import get_headers

logger = logging.getLogger(__name__)

like_bp = Blueprint('like_bp', __name__)

_SERVERS = {}
_token_cache = None

REQUEST_TIMEOUT = 15   # bumped from 10 -> gives slow servers more room
MAX_RETRIES = 3        # retry attempts per token/region before giving up


async def async_post_request(url: str, data: bytes, token: str, retries: int = MAX_RETRIES):
    """POST with retry + real status/exception visibility instead of silent None."""
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            headers = get_headers(token)
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, data=data, headers=headers) as resp:
                    body = await resp.read()
                    if resp.status == 200:
                        return body
                    logger.warning(
                        f"[attempt {attempt}] {url} returned status {resp.status} "
                        f"(token suffix ...{token[-6:] if token else 'N/A'})"
                    )
                    last_error = f"HTTP {resp.status}"
        except asyncio.TimeoutError:
            last_error = "timeout"
            logger.warning(f"[attempt {attempt}] Timeout calling {url}")
        except Exception as e:
            last_error = str(e)
            logger.error(f"[attempt {attempt}] Async request failed: {last_error}")

        if attempt < retries:
            await asyncio.sleep(0.5 * attempt)  # small backoff between retries

    logger.error(f"All {retries} attempts failed for {url}: {last_error}")
    return None


def make_request(uid_enc: str, url: str, token: str):
    data = bytes.fromhex(uid_enc)
    headers = get_headers(token)
    try:
        response = requests.post(url, headers=headers, data=data, timeout=REQUEST_TIMEOUT)
        if response.status_code == 200:
            return decode_info(response.content)
        logger.warning(f"Request failed with status {response.status_code} for {url}")
        return None
    except Exception as e:
        logger.error(f"Request error for {url}: {str(e)}")
        return None


async def detect_player_region(uid: str):
    """
    Try every region, and within a region try ALL available tokens
    (not just tokens[0]) before moving on — a single dead/expired token
    was previously enough to make a valid region look like 'not found'.
    """
    for region_key, server_url in _SERVERS.items():
        tokens = _token_cache.get_tokens(region_key)
        if not tokens:
            logger.warning(f"No tokens cached for region {region_key}, skipping")
            continue

        info_url = f"{server_url}/GetPlayerPersonalShow"
        encoded_uid = bytes.fromhex(encode_uid(uid))

        for idx, token in enumerate(tokens):
            response = await async_post_request(info_url, encoded_uid, token)
            if response:
                player_info = decode_info(response)
                if player_info and player_info.AccountInfo.PlayerNickname:
                    return region_key, player_info
                else:
                    logger.warning(
                        f"Region {region_key} token[{idx}] returned data but decode/nickname was empty"
                    )
            else:
                logger.warning(f"Region {region_key} token[{idx}] failed to fetch player info")

    logger.error(f"UID {uid} not found on any region after checking all tokens")
    return None, None


async def send_likes(uid: str, region: str):
    tokens = _token_cache.get_tokens(region)
    if not tokens:
        logger.error(f"No tokens available to send likes for region {region}")
        return {'sent': 0, 'added': 0}

    like_url = f"{_SERVERS[region]}/LikeProfile"
    encrypted = encrypt_aes(create_protobuf(uid, region))
    encrypted_bytes = bytes.fromhex(encrypted)

    semaphore = asyncio.Semaphore(4)

    async def send_one(token):
        async with semaphore:
            result = await async_post_request(like_url, encrypted_bytes, token)
            await asyncio.sleep(0.15)
            return result

    tasks = [send_one(token) for token in tokens]
    results = await asyncio.gather(*tasks)

    added = sum(1 for r in results if r is not None)
    logger.info(f"send_likes region={region} sent={len(results)} added={added}")

    return {
        'sent': len(results),
        'added': added
    }


@like_bp.route("/like", methods=["GET"])
async def like_player():
    uid = request.args.get("uid")
    try:
        if not uid or not uid.isdigit():
            return jsonify({
                "error": "Invalid UID",
                "message": "Valid numeric UID required",
                "status": 400
            }), 400

        if not any(_token_cache.get_tokens(region) for region in _SERVERS):
            return jsonify({
                "error": "Tokens unavailable",
                "message": "Token refresh is still in progress or failed. Please refresh tokens and try again.",
                "status": 503
            }), 503

        region, player_info = await detect_player_region(uid)
        if not player_info:
            return jsonify({
                "error": "Player not found",
                "message": "Player not found on any server after retrying all tokens/regions. "
                           "Check logs for per-region failure reasons (timeout / bad token / decode error).",
                "status": 404
            }), 404

        before_likes = player_info.AccountInfo.Likes
        player_name = player_info.AccountInfo.PlayerNickname
        info_url = f"{_SERVERS[region]}/GetPlayerPersonalShow"

        send_summary = await send_likes(uid, region)

        after_likes = before_likes
        current_tokens = _token_cache.get_tokens(region)
        if not current_tokens:
            logger.error(f"No tokens available for {region} to verify likes after sending.")
        else:
            for verification_attempt in range(3):
                await asyncio.sleep(2)
                new_info = None
                for token in current_tokens:
                    new_info = make_request(encode_uid(uid), info_url, token)
                    if new_info:
                        break
                if new_info and new_info.AccountInfo.Likes > before_likes:
                    after_likes = new_info.AccountInfo.Likes
                    break
                if new_info:
                    after_likes = new_info.AccountInfo.Likes

        likes_added = max(after_likes - before_likes, 0)

        return jsonify({
            "player": player_name,
            "uid": uid,
            "likes_before": before_likes,
            "likes_after": after_likes,
            "likes_added": likes_added,
            "server_used": region,
            "status": 1 if likes_added > 0 else 2,
            "message": "Likes added successfully" if likes_added > 0 else (
                "Like requests sent, but the game server did not confirm an increase"
                if send_summary.get("added", 0) > 0
                else "Like requests were not accepted by the game server"
            ),
            "requests_sent": send_summary.get("sent", 0),
            "requests_accepted": send_summary.get("added", 0)
        })

    except Exception as e:
        logger.error(f"Like error for UID {uid}: {str(e)}", exc_info=True)
        return jsonify({
            "error": "Internal server error",
            "message": str(e),
            "status": 500
        }), 500


@like_bp.route("/health-check", methods=["GET"])
def health_check():
    try:
        server_details = {
            server: _token_cache.get_status(server)
            for server in _SERVERS
        }
        token_status = {
            server: details["loaded_tokens"] > 0
            for server, details in server_details.items()
        }
        configured_accounts = sum(
            details["configured_accounts"]
            for details in server_details.values()
        )
        loaded_tokens = sum(
            details["loaded_tokens"]
            for details in server_details.values()
        )

        return jsonify({
            "status": "healthy" if all(token_status.values()) else "degraded",
            "servers": token_status,
            "configured_accounts": configured_accounts,
            "loaded_tokens": loaded_tokens,
            "server_details": server_details,
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
    except Exception as e:
        logger.error(f"Health check failed: {str(e)}")
        return jsonify({
            "status": "unhealthy",
            "error": str(e)
        }), 500


@like_bp.route("/refresh-tokens", methods=["GET", "POST"])
def refresh_tokens():
    """Force-refresh all configured account tokens.
    
    Cron triggers this endpoint automatically every 6 hours to keep tokens fresh.
    Can also be called manually. Authentication is optional (can be public).
    """
    expected_key = os.getenv("SESSION_SECRET") or os.getenv("CRON_SECRET")
    allow_keyless_refresh = os.getenv(
        "ALLOW_KEYLESS_REFRESH", "true"
    ).lower() in {"1", "true", "yes"}
    provided_key = request.headers.get("X-Refresh-Key", "")

    if not provided_key:
        authorization = request.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            provided_key = authorization[7:]

    # Check authentication only if key is expected AND keyless is not allowed
    if expected_key and not allow_keyless_refresh:
        if not provided_key or not hmac.compare_digest(provided_key, expected_key):
            return jsonify({
                "status": "unauthorized",
                "error": "Valid refresh key required",
            }), 401

    try:
        servers = _token_cache.refresh_all()
        loaded = sum(result.get("loaded", 0) for result in servers.values())
        configured = sum(result.get("configured", 0) for result in servers.values())

        logger.info(f"Token refresh: {loaded}/{configured} tokens loaded")

        return jsonify({
            "status": "healthy" if loaded > 0 else "degraded",
            "configured_accounts": configured,
            "loaded_tokens": loaded,
            "servers": servers,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }), 200
    except Exception as e:
        logger.error(f"Token refresh failed: {str(e)}", exc_info=True)
        return jsonify({
            "status": "error",
            "error": "Token refresh failed",
        }), 500


@like_bp.route("/auto-refresh", methods=["GET"])
def auto_refresh_tokens():
    """Refresh tokens only when the cache refresh threshold is reached."""
    try:
        server_details = {
            server: _token_cache.get_status(server, refresh=True)
            for server in _SERVERS
        }
        loaded = sum(details["loaded_tokens"] for details in server_details.values())
        configured = sum(details["configured_accounts"] for details in server_details.values())
        refreshed = any(
            details["last_refresh"] and time.time() - details["last_refresh"] < 5
            for details in server_details.values()
        )

        return jsonify({
            "status": "healthy" if loaded > 0 else "degraded",
            "action": "refreshed" if refreshed else "unchanged",
            "configured_accounts": configured,
            "loaded_tokens": loaded,
            "server_details": server_details,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }), 200
    except Exception as e:
        logger.error(f"Automatic token refresh failed: {str(e)}", exc_info=True)
        return jsonify({
            "status": "error",
            "error": "Automatic token refresh failed",
        }), 500


@like_bp.route("/dashboard-api", methods=["GET"])
def dashboard_api():
    """API endpoint for the dashboard. Returns detailed status with timing info."""
    try:
        server_details = {
            server: _token_cache.get_status(server, refresh=request.args.get("fast") != "1")
            for server in _SERVERS
        }
        
        current_time = time.time()
        
        total_configured = sum(
            details["configured_accounts"]
            for details in server_details.values()
        )
        total_loaded = sum(
            details["loaded_tokens"]
            for details in server_details.values()
        )
        
        # Calculate time info
        server_timings = {}
        for server, details in server_details.items():
            last_refresh = details["last_refresh"]
            next_refresh = details["next_refresh"]
            
            server_timings[server] = {
                "last_refresh_ago_seconds": int(current_time - last_refresh) if last_refresh else None,
                "next_refresh_in_seconds": int(max(0, next_refresh - current_time)) if next_refresh else None,
                "last_refresh_timestamp": int(last_refresh) if last_refresh else None,
                "next_refresh_timestamp": int(next_refresh) if next_refresh else None,
            }
        
        return jsonify({
            "status": "healthy" if total_loaded > 0 else "degraded",
            "current_timestamp": int(current_time),
            "total_configured_accounts": total_configured,
            "total_loaded_tokens": total_loaded,
            "server_details": server_details,
            "server_timings": server_timings,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }), 200
    except Exception as e:
        logger.error(f"Dashboard API error: {str(e)}")
        return jsonify({
            "status": "error",
            "error": str(e)
        }), 500


@like_bp.route("/", methods=["GET"])
async def root_home():
    return jsonify({
        "message": "Free Fire Like API",
        "endpoints": {
            "/like?uid=123": "Send like to a player",
            "/health-check": "Check API health",
        }
    })


@like_bp.route("/dashboard", methods=["GET"])
def dashboard():
    """Serve the ultra-enhanced dashboard with logs, refresh status, and like testing."""
    dashboard_html = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Free Fire Like API - Live Dashboard</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        :root {
            --gradient-1: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            --gradient-2: linear-gradient(135deg, #f093fb 0%, #f5576c 100%);
            --gradient-3: linear-gradient(135deg, #4facfe 0%, #00f2fe 100%);
            --gradient-4: linear-gradient(135deg, #43e97b 0%, #38f9d7 100%);
            --gradient-5: linear-gradient(135deg, #fa709a 0%, #fee140 100%);
        }
        html, body { width: 100%; height: 100%; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(-45deg, #ee7752, #e73c7e, #23a6d5, #23d5ab);
            background-size: 400% 400%;
            animation: gradient 15s ease infinite;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
            color: #1a1a2e;
            overflow-x: hidden;
        }
        @keyframes gradient {
            0% { background-position: 0% 50%; }
            50% { background-position: 100% 50%; }
            100% { background-position: 0% 50%; }
        }
        .container { max-width: 1600px; width: 100%; }
        .login-section { display: block; }
        .login-section.hidden { display: none; }
        .dashboard-section { display: none; }
        .dashboard-section.active { display: block; }
        .login-card {
            background: rgba(255, 255, 255, 0.95);
            backdrop-filter: blur(20px);
            border-radius: 30px;
            padding: 60px;
            box-shadow: 0 30px 90px rgba(0, 0, 0, 0.3);
            text-align: center;
            animation: slideIn 0.6s cubic-bezier(0.34, 1.56, 0.64, 1);
            border: 2px solid rgba(255, 255, 255, 0.9);
        }
        .login-card h1 {
            font-size: 38px;
            font-weight: 900;
            margin-bottom: 15px;
            background: var(--gradient-2);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            letter-spacing: 1px;
        }
        .login-form {
            display: flex;
            flex-direction: column;
            gap: 20px;
            margin-top: 35px;
        }
        .form-input {
            padding: 16px 20px;
            border: 2px solid #e0e0e0;
            border-radius: 15px;
            font-size: 15px;
            font-weight: 500;
            transition: all 0.3s;
            background: rgba(255, 255, 255, 0.9);
        }
        .form-input:focus {
            outline: none;
            border-color: transparent;
            box-shadow: 0 0 0 3px rgba(240, 147, 251, 0.4);
            background: white;
        }
        .btn {
            padding: 16px 40px;
            border: none;
            border-radius: 15px;
            font-size: 14px;
            font-weight: 800;
            cursor: pointer;
            transition: all 0.3s;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 10px;
            text-transform: uppercase;
            letter-spacing: 1px;
        }
        .btn-primary {
            background: var(--gradient-2);
            color: white;
            box-shadow: 0 10px 30px rgba(245, 87, 108, 0.3);
        }
        .btn-primary:hover { transform: translateY(-3px); box-shadow: 0 15px 40px rgba(245, 87, 108, 0.4); }
        .btn-secondary {
            background: rgba(255, 255, 255, 0.2);
            color: white;
            border: 2px solid white;
        }
        .btn-secondary:hover { background: white; color: #667eea; }
        .btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 30px;
            flex-wrap: wrap;
            gap: 20px;
            animation: slideDown 0.5s ease;
        }
        .header h1 {
            font-size: 32px;
            font-weight: 900;
            color: white;
            text-shadow: 0 3px 10px rgba(0, 0, 0, 0.3);
            letter-spacing: 1px;
        }
        .header-actions { display: flex; gap: 12px; flex-wrap: wrap; }
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
            gap: 18px;
            margin-bottom: 25px;
        }
        .stat-card {
            background: rgba(255, 255, 255, 0.95);
            border-radius: 20px;
            padding: 25px;
            box-shadow: 0 15px 40px rgba(0, 0, 0, 0.15);
            animation: zoomIn 0.5s cubic-bezier(0.34, 1.56, 0.64, 1);
            border: none;
            position: relative;
            overflow: hidden;
        }
        .stat-card::before {
            content: '';
            position: absolute;
            top: 0;
            left: 0;
            right: 0;
            height: 5px;
        }
        .stat-card:nth-child(1)::before { background: var(--gradient-1); }
        .stat-card:nth-child(2)::before { background: var(--gradient-2); }
        .stat-card:nth-child(3)::before { background: var(--gradient-3); }
        .stat-card:nth-child(4)::before { background: var(--gradient-4); }
        .stat-card:nth-child(5)::before { background: var(--gradient-5); }
        .stat-label { color: #999; font-size: 11px; text-transform: uppercase; letter-spacing: 1.3px; margin-bottom: 8px; font-weight: 800; }
        .stat-value { font-size: 42px; font-weight: 900; background: var(--gradient-1); -webkit-background-clip: text; -webkit-text-fill-color: transparent; margin-bottom: 6px; }
        .stat-card:nth-child(2) .stat-value { background: var(--gradient-2); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
        .stat-card:nth-child(3) .stat-value { background: var(--gradient-3); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
        .stat-card:nth-child(4) .stat-value { background: var(--gradient-4); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
        .stat-card:nth-child(5) .stat-value { background: var(--gradient-5); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
        .stat-desc { color: #bbb; font-size: 12px; font-weight: 700; }
        .card {
            background: rgba(255, 255, 255, 0.95);
            border-radius: 20px;
            padding: 30px;
            box-shadow: 0 15px 40px rgba(0, 0, 0, 0.15);
            margin-bottom: 20px;
            animation: slideUp 0.6s cubic-bezier(0.34, 1.56, 0.64, 1) 0.2s both;
            border: 1px solid rgba(255, 255, 255, 0.9);
        }
        .card h2 {
            color: #1a1a2e;
            margin-bottom: 20px;
            font-size: 20px;
            font-weight: 900;
            background: var(--gradient-3);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            letter-spacing: 0.5px;
        }
        .try-like-section {
            display: flex;
            gap: 12px;
            margin-bottom: 20px;
            flex-wrap: wrap;
        }
        .try-like-section input {
            flex: 1;
            min-width: 200px;
            padding: 14px 18px;
            border: 2px solid #e0e0e0;
            border-radius: 12px;
            font-size: 14px;
            font-weight: 600;
            transition: all 0.3s;
        }
        .try-like-section input:focus {
            outline: none;
            border-color: transparent;
            box-shadow: 0 0 0 3px rgba(79, 172, 254, 0.3);
        }
        .try-like-section button {
            padding: 14px 30px;
            background: var(--gradient-4);
            color: white;
            border: none;
            border-radius: 12px;
            font-weight: 800;
            cursor: pointer;
            transition: all 0.3s;
            text-transform: uppercase;
            font-size: 12px;
            letter-spacing: 1px;
        }
        .try-like-section button:hover { transform: translateY(-2px); }
        .try-like-section button:disabled { opacity: 0.5; }
        .logs-container {
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
            border-radius: 15px;
            padding: 20px;
            max-height: 300px;
            overflow-y: auto;
            margin-top: 15px;
            border: 2px solid rgba(79, 172, 254, 0.3);
            font-family: 'Courier New', monospace;
        }
        .log-entry {
            color: #00ff88;
            font-size: 12px;
            padding: 8px;
            border-left: 3px solid #00ff88;
            margin-bottom: 5px;
            border-radius: 4px;
            background: rgba(0, 255, 136, 0.08);
        }
        .log-entry.error { color: #ff6b6b; border-left-color: #ff6b6b; background: rgba(255, 107, 107, 0.08); }
        .log-entry.info { color: #64b5f6; border-left-color: #64b5f6; background: rgba(100, 181, 246, 0.08); }
        .log-entry.success { color: #81c784; border-left-color: #81c784; background: rgba(129, 199, 132, 0.08); }
        .error-box {
            background: linear-gradient(135deg, rgba(244, 67, 54, 0.12) 0%, rgba(229, 57, 53, 0.12) 100%);
            border: 2px solid #f44336;
            color: #d32f2f;
            padding: 16px;
            border-radius: 12px;
            margin-bottom: 18px;
            animation: shake 0.5s;
            font-weight: 700;
        }
        .server-item {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 18px;
            border: 1px solid #f0f0f0;
            border-radius: 15px;
            margin-bottom: 12px;
            background: linear-gradient(135deg, rgba(255, 255, 255, 0.6) 0%, rgba(240, 147, 251, 0.08) 100%);
            transition: all 0.3s;
        }
        .server-item:hover { background: linear-gradient(135deg, rgba(79, 172, 254, 0.12) 0%, rgba(0, 242, 254, 0.12) 100%); box-shadow: 0 8px 25px rgba(79, 172, 254, 0.2); transform: translateY(-2px); }
        .server-name { font-weight: 900; color: #1a1a2e; min-width: 80px; background: var(--gradient-4); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
        .server-info { display: flex; gap: 30px; flex: 1; justify-content: center; flex-wrap: wrap; text-align: center; }
        .info-item { min-width: 120px; }
        .info-label { color: #aaa; font-size: 10px; text-transform: uppercase; letter-spacing: 1.1px; font-weight: 800; margin-bottom: 6px; }
        .info-value { font-size: 20px; font-weight: 900; background: var(--gradient-3); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
        .badge { padding: 8px 16px; border-radius: 25px; font-size: 11px; font-weight: 800; display: inline-block; text-transform: uppercase; letter-spacing: 0.8px; }
        .badge-success { background: linear-gradient(135deg, rgba(67, 233, 123, 0.25) 0%, rgba(56, 249, 215, 0.25) 100%); color: #1db584; border: 2px solid #1db584; }
        .badge-warning { background: linear-gradient(135deg, rgba(255, 169, 66, 0.25) 0%, rgba(255, 183, 77, 0.25) 100%); color: #ff9800; border: 2px solid #ff9800; }
        .loading { display: none; text-align: center; padding: 60px; color: white; }
        .spinner { border: 5px solid rgba(255, 255, 255, 0.3); border-top: 5px solid white; border-radius: 50%; width: 50px; height: 50px; animation: spin 1s linear infinite; margin: 0 auto 20px; box-shadow: 0 0 30px rgba(255, 255, 255, 0.5); }
        @keyframes slideIn { from { opacity: 0; transform: translateY(-40px); } to { opacity: 1; transform: translateY(0); } }
        @keyframes slideDown { from { opacity: 0; transform: translateY(-20px); } to { opacity: 1; transform: translateY(0); } }
        @keyframes slideUp { from { opacity: 0; transform: translateY(30px); } to { opacity: 1; transform: translateY(0); } }
        @keyframes zoomIn { from { opacity: 0; transform: scale(0.9); } to { opacity: 1; transform: scale(1); } }
        @keyframes spin { to { transform: rotate(360deg); } }
        @keyframes shake { 0%, 100% { transform: translateX(0); } 25% { transform: translateX(-12px); } 75% { transform: translateX(12px); } }
        @import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap');
        :root { --ink: #17202a; --muted: #71808d; --paper: #f7f8f5; --line: #e4e9e5; --mint: #c9f7df; --green: #12805c; --coral: #ff725e; --navy: #172b3a; }
        body { font-family: 'DM Sans', sans-serif; background: radial-gradient(circle at 12% 12%, rgba(255, 206, 171, .65), transparent 28%), radial-gradient(circle at 90% 84%, rgba(176, 235, 215, .7), transparent 32%), #edf1ec; color: var(--ink); animation: none; align-items: flex-start; padding: 38px 24px; }
        .container { max-width: 1180px; }
        .login-card { max-width: 390px; margin: 10vh auto 0; padding: 38px; background: rgba(255, 255, 255, .88); border: 1px solid rgba(255, 255, 255, .95); border-radius: 18px; box-shadow: 0 24px 65px rgba(33, 53, 61, .14); }
        .login-card h1, .header h1, .card h2 { font-family: 'Space Grotesk', sans-serif; }
        .login-card h1 { color: var(--ink); background: none; -webkit-text-fill-color: initial; font-size: 30px; letter-spacing: -.5px; margin-bottom: 8px; }
        .login-card::before { content: 'FF / CONTROL CENTER'; display: block; color: var(--coral); font: 700 10px 'Space Grotesk', sans-serif; letter-spacing: 2px; margin-bottom: 16px; }
        .login-card::after { content: '●  SYSTEM READY'; display: block; margin-top: 22px; color: #5b746b; font: 700 9px 'Space Grotesk', sans-serif; letter-spacing: 1.5px; }
        .login-subtitle { max-width: 250px; margin: 0 auto; color: var(--muted); font-size: 12px; line-height: 1.6; }
        .login-mark { width: 42px; height: 42px; display: grid; place-items: center; margin: 0 auto 20px; border-radius: 12px; color: #d9fff0; background: var(--navy); box-shadow: 0 10px 22px rgba(23, 43, 58, .2); font: 700 15px 'Space Grotesk', sans-serif; }
        .login-form { gap: 12px; margin-top: 24px; }
        .form-input, .try-like-section input { background: var(--paper); border: 1px solid var(--line); border-radius: 10px; color: var(--ink); }
        .form-input { padding: 14px 15px; }
        .form-input:focus, .try-like-section input:focus { border-color: #75b69a; box-shadow: 0 0 0 4px rgba(117, 182, 154, .18); }
        .btn { border-radius: 10px; padding: 13px 18px; font: 700 12px 'DM Sans', sans-serif; letter-spacing: .5px; text-transform: none; }
        .btn-primary { background: var(--navy); box-shadow: 0 10px 22px rgba(23, 43, 58, .2); }
        .btn-primary:hover { background: #23465c; transform: translateY(-2px); }
        .btn-secondary { background: rgba(23, 43, 58, .84); border: 1px solid rgba(255,255,255,.35); }
        .btn-secondary:hover { background: var(--navy); color: white; }
        .header { margin-bottom: 22px; }
        .header h1 { font-size: 30px; letter-spacing: -.8px; text-shadow: none; }
        .stats-grid { gap: 12px; margin-bottom: 16px; }
        .stat-card, .card { background: rgba(255,255,255,.86); border: 1px solid rgba(255,255,255,.95); border-radius: 14px; box-shadow: 0 14px 32px rgba(33, 53, 61, .08); }
        .stat-card { padding: 20px; }
        .stat-card::before { height: 3px; }
        .stat-label, .info-label { color: var(--muted); font-size: 10px; letter-spacing: 1px; }
        .stat-value { font: 700 34px 'Space Grotesk', sans-serif; background: none; -webkit-text-fill-color: initial; color: var(--ink); }
        .stat-card:nth-child(n) .stat-value { background: none; -webkit-text-fill-color: initial; color: var(--ink); }
        .stat-desc { color: var(--muted); }
        .card { padding: 22px; margin-bottom: 14px; }
        .card h2 { color: var(--ink); background: none; -webkit-text-fill-color: initial; font-size: 17px; margin-bottom: 16px; }
        .try-like-section { margin-bottom: 14px; }
        .try-like-section input { padding: 13px 15px; }
        .try-like-section button { border-radius: 10px; background: var(--coral); padding: 13px 22px; font: 700 12px 'DM Sans', sans-serif; text-transform: none; letter-spacing: .3px; box-shadow: 0 8px 18px rgba(255,114,94,.22); }
        .try-like-section button:hover { background: #e95d4d; transform: translateY(-2px); }
        .try-like-section button.processing, #refreshBtn.processing { cursor: wait; background: #80908b; }
        .server-item { padding: 15px; margin-bottom: 9px; border: 1px solid var(--line); border-radius: 10px; background: rgba(247,248,245,.7); }
        .server-item:hover { box-shadow: inset 0 0 0 1px rgba(125, 221, 196, .3), 0 0 16px rgba(125, 221, 196, .12); transform: translateY(-2px); }
        .server-name { color: var(--ink); background: none; -webkit-text-fill-color: initial; }
        .info-value { color: var(--ink); background: none; -webkit-text-fill-color: initial; font: 700 18px 'Space Grotesk', sans-serif; }
        .badge { border-radius: 7px; padding: 6px 10px; }
        .logs-container { background: #172b3a; border: 0; border-radius: 10px; box-shadow: inset 0 0 0 1px rgba(255,255,255,.08); }
        .log-entry { font-size: 11px; }
        .response-panel { margin-top: 12px; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; background: #f4f6f3; }
        .response-panel summary { cursor: pointer; padding: 11px 13px; color: var(--muted); font-size: 11px; font-weight: 700; }
        .response-panel pre { margin: 0; padding: 14px; max-height: 260px; overflow: auto; color: #29424d; font: 11px/1.6 'DM Sans', sans-serif; white-space: pre-wrap; word-break: break-word; border-top: 1px solid var(--line); }
        body { position: relative; isolation: isolate; background: radial-gradient(circle at 16% 8%, rgba(35, 132, 122, .24), transparent 30%), radial-gradient(circle at 84% 78%, rgba(29, 82, 107, .28), transparent 34%), #07151b; }
        body::before { content: ''; position: fixed; inset: 0; z-index: -2; pointer-events: none; opacity: .48; background-image: linear-gradient(rgba(96, 207, 184, .13) 1px, transparent 1px), linear-gradient(90deg, rgba(96, 207, 184, .13) 1px, transparent 1px), linear-gradient(rgba(96, 207, 184, .05) 1px, transparent 1px), linear-gradient(90deg, rgba(96, 207, 184, .05) 1px, transparent 1px); background-size: 72px 72px, 72px 72px, 18px 18px, 18px 18px; transform: perspective(700px) rotateX(5deg) scale(1.08); transform-origin: center bottom; animation: matrixDrift 24s linear infinite; }
        body::after { content: ''; position: fixed; inset: 0; z-index: -1; pointer-events: none; opacity: .22; background: repeating-linear-gradient(0deg, transparent 0, transparent 3px, rgba(144, 255, 218, .035) 4px), linear-gradient(115deg, transparent 35%, rgba(90, 229, 197, .12) 50%, transparent 65%); background-size: auto, 220% 100%; animation: scanSweep 12s ease-in-out infinite; }
        .container { position: relative; z-index: 1; }
        .header h1 { color: #f2fbf7; }
        @keyframes matrixDrift { from { background-position: 0 0, 0 0, 0 0, 0 0; } to { background-position: 0 72px, 72px 0, 0 18px, 18px 0; } }
        @keyframes scanSweep { 0%, 35% { background-position: 0 0, -100% 0; } 70%, 100% { background-position: 0 0, 100% 0; } }
        .login-card, .stat-card, .card { background: rgba(12, 31, 40, .9); border-color: rgba(125, 221, 196, .18); box-shadow: 0 22px 55px rgba(0, 0, 0, .28), inset 0 1px 0 rgba(255,255,255,.06); color: #e8f6f1; }
        .login-card h1, .card h2 { color: #e8f6f1; }
        .login-subtitle, .stat-desc { color: #91aaa9; }
        .stat-label, .info-label { color: #88a6a3; }
        .stat-value, .stat-card:nth-child(n) .stat-value, .info-value { color: #d8fff0; }
        .form-input, .try-like-section input { background: #102832; border-color: rgba(125, 221, 196, .2); color: #e8f6f1; }
        .form-input::placeholder, .try-like-section input::placeholder { color: #6e8988; }
        .server-item { background: rgba(16, 40, 50, .72); border-color: rgba(125, 221, 196, .16); }
        .server-name { color: #bdf8e1; }
        .response-panel { background: rgba(16, 40, 50, .72); border-color: rgba(125, 221, 196, .16); }
        .response-panel summary { color: #a4c5bf; }
        .response-panel pre { color: #bdebdc; border-color: rgba(125, 221, 196, .16); }
        .error-box { background: rgba(255, 114, 94, .14); color: #ffb0a4; border-color: rgba(255, 114, 94, .65); }
        @media (max-width: 640px) { body { padding: 18px 12px; } .header { align-items: flex-start; } .header-actions { width: 100%; } .header-actions .btn { flex: 1; } .server-item { align-items: flex-start; flex-direction: column; gap: 12px; } .server-info { width: 100%; justify-content: space-between; gap: 8px; } .info-item { min-width: 60px; } }
    </style>
</head>
<body>
    <div class="container">
        <div class="login-section">
            <div class="login-card">
                <div class="login-mark">FF</div>
                <h1>Dashboard</h1>
                <p class="login-subtitle">A focused control room for your Free Fire like service.</p>
                <div class="login-form">
                    <input type="password" id="secretKey" class="form-input" placeholder="Secret Key (optional)" />
                    <button class="btn btn-primary" onclick="login()">Enter Dashboard</button>
                </div>
            </div>
        </div>

        <div class="dashboard-section">
            <div class="header">
                <h1>Live Dashboard</h1>
                <div class="header-actions">
                    <button class="btn btn-secondary" id="refreshBtn" onclick="refreshTokens()">Refresh Tokens</button>
                    <button class="btn btn-secondary" onclick="logout()">Logout</button>
                </div>
            </div>

            <div id="errorBox"></div>

            <div class="stats-grid">
                <div class="stat-card">
                    <div class="stat-label">Status</div>
                    <div class="stat-value" id="statusValue">-</div>
                    <div class="stat-desc">Overall</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">Configured</div>
                    <div class="stat-value" id="totalAccounts">0</div>
                    <div class="stat-desc">Accounts</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">Loaded</div>
                    <div class="stat-value" id="totalTokens">0</div>
                    <div class="stat-desc">Tokens</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">Last</div>
                    <div class="stat-value" id="lastUpdate" style="font-size: 20px;">-</div>
                    <div class="stat-desc">Update Ago</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">Next</div>
                    <div class="stat-value" id="nextUpdate" style="font-size: 20px;">-</div>
                    <div class="stat-desc">Update In</div>
                </div>
            </div>

            <div class="card">
                <h2>Try Like a Player</h2>
                <div class="try-like-section">
                    <input type="text" id="uidInput" placeholder="Enter Player UID (e.g., 1234567890)" />
                    <button onclick="tryLike()" id="tryLikeBtn">Send Like</button>
                </div>
                <div id="likeResultBox"></div>
                <details class="response-panel" id="responsePanel" open>
                    <summary>Latest API response</summary>
                    <pre id="rawResponse">No request yet.</pre>
                </details>
            </div>

            <div class="card">
                <h2>Server Status</h2>
                <div id="serverStatus"></div>
            </div>

            <div class="card">
                <h2>Live Logs</h2>
                <div class="logs-container" id="logsContainer">
                    <div class="log-entry info">Waiting for activity...</div>
                </div>
            </div>
        </div>

        <div class="loading" id="loadingDiv">
            <div class="spinner"></div>
            <p>Loading...</p>
        </div>
    </div>

    <script>
        const API = window.location.origin;
        let secretKey = '';
        let logs = [];

        function addLog(msg, type = 'info') {
            logs.push({msg, type});
            const container = document.getElementById('logsContainer');
            const entry = document.createElement('div');
            entry.className = 'log-entry ' + type;
            entry.textContent = '> ' + msg;
            container.appendChild(entry);
            container.scrollTop = container.scrollHeight;
        }

        function showLoading(show) {
            document.getElementById('loadingDiv').style.display = show ? 'block' : 'none';
        }

        function showError(msg) {
            const box = document.getElementById('errorBox');
            box.innerHTML = msg ? '<div class="error-box">' + msg + '</div>' : '';
        }

        function showResponse(data, status) {
            const output = document.getElementById('rawResponse');
            output.textContent = 'HTTP ' + status + '\\n' + JSON.stringify(data, null, 2);
            document.getElementById('responsePanel').open = true;
        }

        async function login() {
            secretKey = document.getElementById('secretKey').value;
            showLoading(false);
            addLog('Connecting...');
            try {
                const res = await fetch(API + '/dashboard-api?fast=1');
                const data = await res.json();
                if (res.ok) {
                    addLog('Connected!', 'success');
                    updateDashboard(data);
                    document.querySelector('.login-section').classList.add('hidden');
                    document.querySelector('.dashboard-section').classList.add('active');
                    showLoading(false);
                    localStorage.setItem('ff_dashboard_logged_in', 'true');
                    if (secretKey) {
                        localStorage.setItem('ff_dashboard_secret', secretKey);
                    }
                    fetch(API + '/dashboard-api').then(r => r.json()).then(updateDashboard).catch(e => addLog('Background refresh: ' + e.message, 'error'));
                    setInterval(() => fetch(API + '/dashboard-api').then(r => r.json()).then(updateDashboard), 30000);
                    setInterval(updateTimers, 1000);
                } else {
                    showError('Failed to load');
                    showLoading(false);
                }
            } catch (e) {
                addLog('Error: ' + e.message, 'error');
                showError('Error: ' + e.message);
                showLoading(false);
            }
        }

        function updateDashboard(data) {
            document.getElementById('statusValue').textContent = data.status === 'healthy' ? 'Healthy' : 'Degraded';
            document.getElementById('totalAccounts').textContent = data.total_configured_accounts;
            document.getElementById('totalTokens').textContent = data.total_loaded_tokens;
            window.timingData = data.server_timings;
            updateTimers();
            updateServerList(data);
        }

        function updateTimers() {
            if (!window.timingData) return;
            let minAgo = Infinity, minIn = Infinity;
            for (const timing of Object.values(window.timingData)) {
                if (timing.last_refresh_ago_seconds !== null) minAgo = Math.min(minAgo, timing.last_refresh_ago_seconds);
                if (timing.next_refresh_in_seconds !== null) minIn = Math.min(minIn, timing.next_refresh_in_seconds);
            }
            document.getElementById('lastUpdate').textContent = minAgo === Infinity ? '-' : formatTime(minAgo);
            document.getElementById('nextUpdate').textContent = minIn === Infinity ? '-' : formatTime(minIn);
        }

        function formatTime(s) {
            if (s === null || s === Infinity) return '-';
            const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
            if (h > 0) return h + 'h ' + m + 'm';
            if (m > 0) return m + 'm ' + sec + 's';
            return sec + 's';
        }

        function updateServerList(data) {
            let html = '';
            for (const [server, detail] of Object.entries(data.server_details)) {
                const timing = window.timingData[server] || {};
                const status = detail.loaded_tokens > 0 ? 'success' : 'warning';
                const statusText = detail.loaded_tokens > 0 ? 'Loaded' : 'No Tokens';
                html += '<div class="server-item"><div class="server-name">' + server + '</div><div class="server-info"><div class="info-item"><div class="info-label">Accounts</div><div class="info-value">' + detail.configured_accounts + '</div></div><div class="info-item"><div class="info-label">Tokens</div><div class="info-value">' + detail.loaded_tokens + '</div></div><div class="info-item"><div class="info-label">Last</div><div class="info-value">' + formatTime(timing.last_refresh_ago_seconds) + '</div></div><div class="info-item"><div class="info-label">Next</div><div class="info-value">' + formatTime(timing.next_refresh_in_seconds) + '</div></div><span class="badge badge-' + status + '">' + statusText + '</span></div></div>';
            }
            document.getElementById('serverStatus').innerHTML = html;
        }

        async function refreshTokens() {
            const btn = document.getElementById('refreshBtn');
            btn.disabled = true;
            btn.classList.add('processing');
            const originalText = btn.textContent;
            btn.textContent = 'Refreshing...';
            logs = [];
            document.getElementById('logsContainer').innerHTML = '';
            addLog('Starting token refresh...');
            try {
                const headers = {};
                if (secretKey) headers['X-Refresh-Key'] = secretKey;
                const res = await fetch(API + '/refresh-tokens', { method: 'POST', headers });
                const data = await res.json();
                showResponse(data, res.status);
                if (res.ok) {
                    addLog('Response: ' + data.status + ' (' + data.loaded_tokens + '/' + data.configured_accounts + ' tokens) [200]', 'success');
                    for (const [server, result] of Object.entries(data.servers)) {
                        addLog(server + ': ' + result.loaded + '/' + result.configured + ' accounts [200]', 'success');
                    }
                    setTimeout(() => login(), 500);
                } else {
                    addLog('Failed: ' + (data.error || 'Unknown') + ' [' + res.status + ']', 'error');
                    btn.disabled = false;
                }
            } catch (e) {
                addLog('Error: ' + e.message + ' [400]', 'error');
                showResponse({error: e.message}, 0);
            }
            btn.classList.remove('processing');
            btn.textContent = originalText;
            btn.disabled = false;
        }

        async function tryLike() {
            const uid = document.getElementById('uidInput').value;
            const btn = document.getElementById('tryLikeBtn');
            const resultBox = document.getElementById('likeResultBox');
            
            if (!uid || !/^\d+$/.test(uid)) {
                resultBox.innerHTML = '<div class="error-box">Please enter a valid numeric UID</div>';
                addLog('Invalid UID: ' + uid, 'error');
                return;
            }
            
            btn.disabled = true;
            btn.classList.add('processing');
            const originalText = btn.textContent;
            btn.textContent = 'Processing...';
            resultBox.innerHTML = '';
            addLog('Trying like for UID: ' + uid);
            
            try {
                const res = await fetch(API + '/like?uid=' + uid);
                const body = await res.text();
                let data;
                try {
                    data = body ? JSON.parse(body) : { error: 'Empty response from server' };
                } catch (_) {
                    data = { error: body || 'Invalid response from server' };
                }
                showResponse(data, res.status);
                
                if (res.status === 200 && data.status === 1) {
                    addLog('UID ' + uid + ': SUCCESS - Added ' + data.likes_added + ' likes [200]', 'success');
                    resultBox.innerHTML = '<div style="background: linear-gradient(135deg, rgba(67, 233, 123, 0.2), rgba(56, 249, 215, 0.2)); border: 2px solid #1db584; color: #1db584; padding: 20px; border-radius: 15px; font-weight: 700;"><strong>Success!</strong><br>Player: ' + data.player + '<br>Likes: ' + data.likes_before + ' → ' + data.likes_after + '<br>Added: ' + data.likes_added + '</div>';
                } else if (res.status === 200) {
                    addLog('UID ' + uid + ': NO UPDATE - Already liked [200]', 'info');
                    resultBox.innerHTML = '<div style="background: linear-gradient(135deg, rgba(255, 169, 66, 0.2), rgba(255, 183, 77, 0.2)); border: 2px solid #ff9800; color: #ff9800; padding: 20px; border-radius: 15px; font-weight: 700;"><strong>No Update</strong><br>Player: ' + data.player + '<br>Already liked or limit reached</div>';
                } else if (res.status === 404) {
                    addLog('UID ' + uid + ': NOT FOUND [404]', 'error');
                    resultBox.innerHTML = '<div class="error-box">Player not found [404]</div>';
                } else {
                    addLog('UID ' + uid + ': ERROR [' + res.status + ']', 'error');
                    resultBox.innerHTML = '<div class="error-box">' + (data.message || 'Unknown error') + '</div>';
                }
            } catch (e) {
                addLog('UID ' + uid + ': ERROR - ' + e.message + ' [400]', 'error');
                showResponse({error: e.message}, 0);
                resultBox.innerHTML = '<div class="error-box">Error: ' + e.message + '</div>';
            }
            btn.classList.remove('processing');
            btn.textContent = originalText;
            btn.disabled = false;
        }

        function logout() {
            document.querySelector('.dashboard-section').classList.remove('active');
            document.querySelector('.login-section').classList.remove('hidden');
            document.getElementById('secretKey').value = '';
            secretKey = '';
            localStorage.removeItem('ff_dashboard_logged_in');
            localStorage.removeItem('ff_dashboard_secret');
            addLog('Logged out', 'info');
        }

        function autoLoginIfPersisted() {
            if (localStorage.getItem('ff_dashboard_logged_in') === 'true') {
                const savedSecret = localStorage.getItem('ff_dashboard_secret') || '';
                document.getElementById('secretKey').value = savedSecret;
                secretKey = savedSecret;
                addLog('Auto-logging in...', 'info');
                login();
            }
        }

        window.addEventListener('load', autoLoginIfPersisted);

        document.getElementById('secretKey')?.addEventListener('keypress', function(e) {
            if (e.key === 'Enter') login();
        });
        
        document.getElementById('uidInput')?.addEventListener('keypress', function(e) {
            if (e.key === 'Enter') tryLike();
        });
    </script>
</body>
</html>
"""
    return dashboard_html, 200, {'Content-Type': 'text/html; charset=utf-8'}



def initialize_routes(app_instance, servers_config, token_cache_instance):
    global _SERVERS, _token_cache
    _SERVERS = servers_config
    _token_cache = token_cache_instance
    app_instance.register_blueprint(like_bp)
