"""Server-owned assistant access codes. Provider keys never leave the agent host."""
import argparse
import base64
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import time
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def config_path():
    return Path(os.environ.get("ASSISTANT_ACCESS_CODES_FILE", "~/.config/meet-assistant/access-codes.json")).expanduser()


def read_config():
    value = json.loads(config_path().read_text())
    if not isinstance(value, dict) or not isinstance(value.get("codes"), dict):
        raise ValueError("Access configuration is invalid")
    return value


def _encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _sign(payload, secret):
    if not secret:
        raise ValueError("Signing secret is required")
    return _encode(hmac.new(secret.encode(), ("meet-assistant-v1." + payload).encode(), hashlib.sha256).digest())


class AccessExpired(ValueError):
    pass


def _entry_for(config, code_id, *, now=None, allow_expired=False):
    entry = config["codes"].get(code_id)
    if not isinstance(entry, dict) or entry.get("enabled") is not True:
        raise ValueError("Access denied")
    expiry = entry.get("expires_at")
    if expiry is not None:
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry) or expiry <= 0:
            raise ValueError("Access denied")
        if not allow_expired and (time.time() if now is None else now) >= expiry:
            raise AccessExpired("Access expired")
    elif entry.get("demo") is True:
        raise ValueError("Demo access requires an expiry")
    return entry


def _key_for(config, code_id, *, now=None):
    entry = _entry_for(config, code_id, now=now)
    key_env = entry.get("key_env", "")
    if not isinstance(key_env, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key_env):
        raise ValueError("Access denied")
    key = os.environ.get(key_env, "").strip()
    if not key:
        raise ValueError("Access denied")
    return key


def access_info(code, *, now=None):
    code_id = hashlib.sha256(normalize_code(code).encode()).hexdigest()
    entry = _entry_for(read_config(), code_id, now=now, allow_expired=True)
    expiry = entry.get("expires_at")
    return {"kind": "demo" if entry.get("demo") is True else "standard",
            "expiresAt": int(expiry * 1000) if expiry is not None else None,
            "expired": expiry is not None and (time.time() if now is None else now) >= expiry}


def normalize_code(code):
    if not isinstance(code, str):
        raise ValueError("Access denied")
    code = code.strip()
    if re.fullmatch(r"[0-9]{4}-?[0-9]{4}", code):
        return code.replace("-", "")
    if not 20 <= len(code) <= 256:
        raise ValueError("Access denied")
    return code


def issue_grant(code, room, identity, *, now=None):
    code = normalize_code(code)
    if not isinstance(room, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", room):
        raise ValueError("Access denied")
    if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", identity):
        raise ValueError("Access denied")
    code_id = hashlib.sha256(code.encode()).hexdigest()
    current = time.time() if now is None else now
    config = read_config()
    _key_for(config, code_id, now=current)
    info = access_info(code, now=current)
    expires = min(int(current) + 90, int(config["codes"][code_id].get("expires_at", current + 90)))
    claims = {"v": 1, "aud": "meet-assistant", "room": room, "identity": identity, "code_id": code_id, "exp": expires}
    payload = _encode(json.dumps(claims, separators=(",", ":")).encode())
    grant = payload + "." + _sign(payload, os.environ.get("LIVEKIT_API_SECRET", ""))
    return {"grant": grant, "room": room, "expiresAt": expires * 1000, "access": info}


def resolve_grant_key(grant, room, identity, *, now=None):
    if not isinstance(grant, str) or len(grant) > 4096:
        raise ValueError("Access denied")
    try:
        payload, signature = grant.split(".")
        if not hmac.compare_digest(signature, _sign(payload, os.environ.get("LIVEKIT_API_SECRET", ""))):
            raise ValueError("Access denied")
        claims = json.loads(_decode(payload))
        current = time.time() if now is None else now
        if (claims.get("v") != 1 or claims.get("aud") != "meet-assistant"
                or claims.get("room") != room or claims.get("identity") != identity
                or not isinstance(claims.get("exp"), (int, float))
                or not current < claims["exp"] <= current + 100):
            raise ValueError("Access denied")
        return _key_for(read_config(), claims["code_id"], now=current)
    except (KeyError, TypeError, AttributeError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Access denied") from exc


def resolve_grant_deadline(grant, room, identity, *, now=None):
    resolve_grant_key(grant, room, identity, now=now)
    claims = json.loads(_decode(grant.split(".")[0]))
    return _entry_for(read_config(), claims["code_id"], now=now).get("expires_at")


class AccessHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Bodies, access codes and grants must never be written to HTTP logs.
        pass

    def do_POST(self):
        result, status = {"message": "Код доступу недійсний або вимкнений."}, 403
        try:
            expected = os.environ.get("ASSISTANT_ACCESS_SERVICE_TOKEN", "")
            if not expected or not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + expected):
                raise ValueError("Access denied")
            length = int(self.headers.get("Content-Length", "0"))
            if self.path != "/access" or not 0 < length <= 4096:
                raise ValueError("Access denied")
            data = json.loads(self.rfile.read(length))
            result = {"access": access_info(data.get("code"))} if data.get("operation") == "info" else issue_grant(data.get("code"), data.get("room"), data.get("identity"))
            status = 200
        except AccessExpired:
            result, status = {"message": "Строк демонстраційного доступу закінчився."}, 410
        except (ValueError, OSError, TypeError, AttributeError):
            pass
        body = json.dumps(result, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    parser = argparse.ArgumentParser(description="Коди доступу до помічника Meet")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="Створити код; показується лише один раз")
    add.add_argument("--label", required=True)
    add.add_argument("--key-env", default="GEMINI_API_KEY")
    add.add_argument("--short", action="store_true", help="Код із восьми цифр; видавати лише разом з обмеженням спроб на сервері Meet")
    add.add_argument("--ttl-hours", type=float, help="Строк дії коду в годинах, не більше 720")
    add.add_argument("--demo", action="store_true", help="Демонстраційний код; потребує строку дії")
    revoke = sub.add_parser("revoke", help="Вимкнути код за назвою")
    revoke.add_argument("--label", required=True)
    sub.add_parser("list", help="Назви й стан кодів без самих кодів і ключів")
    serve = sub.add_parser("serve", help="Запустити місцеву службу доступу")
    serve.add_argument("--port", type=int, default=8789)
    args = parser.parse_args()
    if args.command == "serve":
        if not os.environ.get("LIVEKIT_API_SECRET") or not os.environ.get("ASSISTANT_ACCESS_SERVICE_TOKEN"):
            parser.error("Потрібні LIVEKIT_API_SECRET і ASSISTANT_ACCESS_SERVICE_TOKEN")
        read_config()
        ThreadingHTTPServer(("127.0.0.1", args.port), AccessHandler).serve_forever()
        return
    file = config_path()
    config = read_config() if file.exists() else {"codes": {}}
    if args.command == "list":
        print(json.dumps([{ "label": value.get("label"), "enabled": value.get("enabled"), "demo": value.get("demo", False), "expires_at": value.get("expires_at") } for value in config["codes"].values()], ensure_ascii=False))
        return
    if args.command == "add":
        if args.ttl_hours is not None and (not math.isfinite(args.ttl_hours) or not 0 < args.ttl_hours <= 720):
            parser.error("Строк має бути більшим за нуль і не більше 720 годин")
        if args.demo and args.ttl_hours is None:
            parser.error("Для демонстраційного коду потрібен --ttl-hours")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", args.key_env):
            parser.error("Некоректна назва змінної ключа")
        if any(row.get("label") == args.label for row in config["codes"].values()):
            parser.error("Така назва вже є. Використайте іншу назву.")
        while True:
            code = str(10000000 + secrets.randbelow(90000000)) if args.short else secrets.token_urlsafe(24)
            if hashlib.sha256(code.encode()).hexdigest() not in config["codes"]:
                break
        config["codes"][hashlib.sha256(code.encode()).hexdigest()] = {"label": args.label, "key_env": args.key_env, "enabled": True}
        if args.ttl_hours is not None:
            config["codes"][hashlib.sha256(code.encode()).hexdigest()]["expires_at"] = int(time.time() + args.ttl_hours * 3600)
        if args.demo:
            config["codes"][hashlib.sha256(code.encode()).hexdigest()]["demo"] = True
    else:
        matches = [row for row in config["codes"].values() if row.get("label") == args.label]
        if not matches:
            parser.error("Такої назви немає")
        for row in matches:
            row["enabled"] = False
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".access-codes-", dir=file.parent)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as output:
        json.dump(config, output, ensure_ascii=False, indent=2)
    os.replace(temporary, file)
    if args.command == "add":
        print(code[:4] + "-" + code[4:] if args.short else code)
    else:
        print("Код вимкнено.")


if __name__ == "__main__":
    main()
