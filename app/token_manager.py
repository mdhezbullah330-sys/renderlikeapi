# app/token_manager.py
import os
import json
import threading
import time
import logging
import requests
from pathlib import Path
from cachetools import TTLCache
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

logger = logging.getLogger(__name__)

AUTH_URLS = [
    os.getenv(
        "AUTH_URL",
        "https://7fjwt-generator-v2.vercel.app/token"
    ),
    os.getenv(
        "AUTH_URL_SECONDARY",
        "https://jwt.thug4ff.xyz/token"
    ),
]
AUTH_URLS = list(dict.fromkeys(url for url in AUTH_URLS if url))

CACHE_DURATION = timedelta(hours=7).seconds
TOKEN_REFRESH_THRESHOLD = timedelta(hours=6).seconds
FAILED_REFRESH_RETRY = int(os.getenv("TOKEN_FAILURE_RETRY_SECONDS", "60"))
TOKEN_FETCH_RETRIES = int(os.getenv("TOKEN_FETCH_RETRIES", "3"))
TOKEN_FETCH_BACKOFF = float(os.getenv("TOKEN_FETCH_BACKOFF_SECONDS", "1"))

# Keep auth-provider traffic below its burst limit by default.
MAX_WORKERS = int(os.getenv("TOKEN_THREADS", "4"))


class TokenCache:
    def __init__(self, servers_config):
        self.cache = TTLCache(maxsize=100, ttl=CACHE_DURATION)
        self.last_refresh = {}
        self.lock = threading.Lock()
        self.servers_config = servers_config
        self.auth_provider_index = 0  # Round-robin counter for auth providers

        # ✅ tuned session for high parallel requests
        self.session = requests.Session()

        from requests.adapters import HTTPAdapter

        adapter = HTTPAdapter(
            pool_connections=50,   # total pools
            pool_maxsize=50,       # per-host connections
            # Retries are handled below so urllib3 does not log credential-
            # bearing query URLs while retrying failed auth requests.
            max_retries=0
        )

        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        
    def get_tokens(self, server_key):
        with self.lock:
            now = time.time()
            cached_tokens = self.cache.get(server_key, [])

            refresh_needed = (
                server_key not in self.cache or
                server_key not in self.last_refresh or
                (
                    not cached_tokens and
                    (now - self.last_refresh.get(server_key, 0)) > FAILED_REFRESH_RETRY
                ) or
                (now - self.last_refresh.get(server_key, 0)) > TOKEN_REFRESH_THRESHOLD
            )

            if refresh_needed:
                self._refresh_tokens(server_key)
                self.last_refresh[server_key] = now

            return self.cache.get(server_key, [])

    def refresh_tokens(self, server_key):
        """Force-refresh every credential configured for one server."""
        with self.lock:
            summary = self._refresh_tokens(server_key)
            self.last_refresh[server_key] = time.time()
            return summary

    def refresh_all(self):
        """Force-refresh every configured server and return safe counts only."""
        return {
            server_key: self.refresh_tokens(server_key)
            for server_key in self.servers_config
        }

    def get_status(self, server_key, refresh=True):
        """Return safe account/token counts and refresh time for health reporting."""
        tokens = self.get_tokens(server_key) if refresh else self.cache.get(server_key, [])
        last_refresh_ts = self.last_refresh.get(server_key, 0)
        return {
            "configured_accounts": len(self._load_credentials(server_key)),
            "loaded_tokens": len(tokens),
            "last_refresh": last_refresh_ts,
            "next_refresh": last_refresh_ts + TOKEN_REFRESH_THRESHOLD if last_refresh_ts else 0,
        }

    # ✅ PARALLEL FETCH
    def _refresh_tokens(self, server_key):
        try:
            creds = self._load_credentials(server_key)

            if not creds:
                self.cache[server_key] = []
                return {"configured": 0, "loaded": 0}

            tokens = []

            start = time.time()

            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                futures = [
                    executor.submit(
                        self._fetch_single_token,
                        user,
                        server_key,
                        AUTH_URLS[index % len(AUTH_URLS)],
                    )
                    for index, user in enumerate(creds)
                ]

                for future in as_completed(futures):
                    token = future.result()
                    if token:
                        tokens.append(token)

            end = time.time()

            logger.info(
                f"⚡ {server_key} tokens fetched: {len(tokens)} "
                f"in {round(end-start,2)} sec with {MAX_WORKERS} threads"
            )

            self.cache[server_key] = tokens
            return {"configured": len(creds), "loaded": len(tokens)}

        except Exception as e:
            logger.error(
                f"Critical refresh error {server_key}: {str(e)}"
            )
            self.cache[server_key] = []
            return {"configured": 0, "loaded": 0}

    # ✅ single worker job with round-robin provider selection
    def _fetch_single_token(self, user, server_key, preferred_auth_url):
        password = user.get("password") or user.get("pass")
        if not password:
            logger.error(f"Fetch error {user.get('uid', 'unknown')}: missing password")
            return None

        params = {
            "uid": user["uid"],
            "password": password
        }

        # Round-robin: start from next provider, loop through all
        start_index = self.auth_provider_index % len(AUTH_URLS)
        self.auth_provider_index += 1
        
        provider_urls = [AUTH_URLS[(start_index + i) % len(AUTH_URLS)] for i in range(len(AUTH_URLS))]

        for provider_index, auth_url in enumerate(provider_urls):
            for attempt in range(1, TOKEN_FETCH_RETRIES + 1):
                try:
                    r = self.session.get(
                        auth_url,
                        params=params,
                        timeout=10
                    )

                    if r.status_code == 200:
                        token = r.json().get("token")
                        if token:
                            return token
                        logger.warning(
                            f"Auth provider {auth_url} returned no token "
                            f"for {user['uid']}"
                        )
                        break

                    logger.warning(
                        f"Auth provider {auth_url} failed for {user['uid']} "
                        f"with HTTP {r.status_code} "
                        f"(attempt {attempt}/{TOKEN_FETCH_RETRIES})"
                    )

                    # Retry transient provider failures, not invalid-client responses.
                    if r.status_code < 500:
                        break
                except Exception as e:
                    logger.warning(
                        f"Auth provider {auth_url} error for {user['uid']}: "
                        f"{type(e).__name__} "
                        f"(attempt {attempt}/{TOKEN_FETCH_RETRIES})"
                    )

                if attempt < TOKEN_FETCH_RETRIES:
                    time.sleep(TOKEN_FETCH_BACKOFF * attempt)

            # Move to the other provider after an unsuccessful provider cycle.
            if provider_index < len(provider_urls) - 1:
                continue

        return None

    def _load_credentials(self, server_key):
        try:
            credentials = []

            # Environment configuration stays primary for deployed environments.
            config_data = os.getenv(f"{server_key}_CONFIG")
            if config_data:
                env_credentials = json.loads(config_data)
                if not isinstance(env_credentials, list):
                    raise ValueError(f"{server_key}_CONFIG must be a JSON array")
                credentials.extend(env_credentials)
            else:
                config_path = Path(__file__).resolve().parent.parent / "config" / f"{server_key.lower()}_config.json"
                if config_path.is_file():
                    with config_path.open("r", encoding="utf-8") as config_file:
                        file_credentials = json.load(config_file)
                    if not isinstance(file_credentials, list):
                        raise ValueError(f"{config_path.name} must contain a JSON array")
                    credentials.extend(file_credentials)

            # Deduplicate credentials
            deduplicated = {}
            for user in credentials:
                uid = str(user.get("uid", "")).strip() if isinstance(user, dict) else ""
                password = (
                    (user.get("password") or user.get("pass"))
                    if isinstance(user, dict)
                    else None
                )
                if uid and password:
                    deduplicated[uid] = {
                        "uid": uid,
                        "password": password,
                    }

            if not deduplicated:
                logger.warning(f"No credentials found for server {server_key}")

            return list(deduplicated.values())

        except Exception as e:
            logger.error(
                f"Credential load error {server_key}: {str(e)}"
            )
            return []


def get_headers(token: str):
    return {
        'User-Agent': "Dalvik/2.1.0 (Linux; U; Android 9; ASUS_Z01QD Build/PI)",
        'Connection': "Keep-Alive",
        'Accept-Encoding': "gzip",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Unity-Version": "2018.4.11f1",
        "X-GA": "v1 1",
        "ReleaseVersion": "OB54"
    }