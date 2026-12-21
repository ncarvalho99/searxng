# SPDX-License-Identifier: AGPL-3.0-or-later
"""Server side of the Quick Answer (AI Overview) feature: signed requests,
provider configuration and storage of the API keys entered by the admin."""

import base64
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import typing as t
import uuid
import zlib

from searx import get_setting, logger

logger = logger.getChild("quick_answer")

TOKEN_TTL = 600  # seconds
USER_AGENT = "searxng-quick-answer/1.0"
_keys_lock = threading.Lock()


def config() -> dict[str, t.Any]:
    return get_setting("quick_answer", None) or {}


def providers() -> dict[str, dict[str, t.Any]]:
    return config().get("providers", {})


def _signature(body: str) -> str:
    key = str(get_setting("server.secret_key")).encode()
    return hmac.new(key, b"quick_answer:" + body.encode(), hashlib.sha256).hexdigest()


def sign_request(payload: dict[str, t.Any]) -> str:
    """Pack a LLM request the browser can send back but can't modify."""
    data = dict(payload, exp=int(time.time()) + TOKEN_TTL)
    body = base64.urlsafe_b64encode(zlib.compress(json.dumps(data).encode())).decode()
    return f"{body}.{_signature(body)}"


def verify_request(token: t.Any) -> dict[str, t.Any] | None:
    if not isinstance(token, str) or not token.isascii():
        return None
    body, _, sig = token.partition(".")
    if not hmac.compare_digest(sig, _signature(body)):
        return None
    data = json.loads(zlib.decompress(base64.urlsafe_b64decode(body)))
    if data["exp"] < time.time():
        return None
    return data


def _keys_file() -> str:
    return config().get("keys_file") or ""


def _stored_keys() -> dict[str, str]:
    path = _keys_file()
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        logger.exception("can't read keys_file")
        return {}


def store_key(provider_id: str, api_key: str) -> None:
    """Save (or with an empty ``api_key`` remove) the key of a provider."""
    path = _keys_file()
    if not path:
        raise ValueError("quick_answer.keys_file is not configured")
    with _keys_lock:
        keys = _stored_keys()
        if api_key:
            keys[provider_id] = api_key
        else:
            keys.pop(provider_id, None)
        # mkstemp creates the file with mode 0600
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(keys, f)
        os.replace(tmp, path)


def api_key(provider_id: str) -> str:
    key = _stored_keys().get(provider_id) or providers().get(provider_id, {}).get("api_key")
    # the environment variable belongs to OmniRoute, never send it elsewhere
    if not key and provider_id.startswith("omniroute"):
        key = os.environ.get("OMNIROUTE_API_KEY")
    return str(key or "")


def headers(provider_id: str) -> dict[str, str]:
    provider = providers()[provider_id]
    ret = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    key = api_key(provider_id)
    if key:
        ret["Authorization"] = f"Bearer {key}"
    # OpenCode Go rejects requests without a session ID per conversation
    if provider.get("session_header"):
        ret[provider["session_header"]] = str(uuid.uuid4())
    return ret


def models_url(provider_id: str) -> str:
    endpoint = providers()[provider_id].get("endpoint", "")
    return endpoint.removesuffix("/chat/completions") + "/models"
