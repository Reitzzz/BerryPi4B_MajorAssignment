import argparse
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass
from getpass import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from time import time


ROLES = {"shipper": "发运人", "receiver_a": "收货人", "visitor": "访客"}
SESSION_SECONDS = 8 * 60 * 60


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def create_accounts(data_dir, passwords):
    if passwords.keys() != ROLES.keys() or any(len(password) < 8 for password in passwords.values()):
        raise ValueError("请为每个预设账号设置至少 8 个字符的密码")
    if len(set(passwords.values())) != len(ROLES):
        raise ValueError("预设账号须使用不同密码")
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    users = {}
    for actor, password in passwords.items():
        salt = secrets.token_bytes(16)
        users[actor] = {"salt": salt.hex(), "hash": password_hash(password, salt).hex()}
    settings = {"key": secrets.token_hex(32), "users": users}
    path = data_dir / "accounts.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        json.dump(settings, stream)


@dataclass(frozen=True)
class Accounts:
    key: bytes
    users: dict[str, tuple[bytes, bytes]]

    @classmethod
    def load(cls, data_dir):
        path = data_dir / "accounts.json"
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise ValueError("accounts.json 必须仅允许运行用户读写")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            key = bytes.fromhex(raw["key"])
            users = {
                actor: (bytes.fromhex(user["salt"]), bytes.fromhex(user["hash"]))
                for actor, user in raw["users"].items()
            }
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ValueError("账号配置格式无效") from error
        if len(key) != 32 or users.keys() != ROLES.keys() or any(
            len(salt) != 16 or len(digest) != 64 for salt, digest in users.values()
        ):
            raise ValueError("账号配置无效")
        return cls(key, users)

    def issue_token(self, actor, ttl=SESSION_SECONDS):
        if actor not in self.users or ttl <= 0:
            raise ValueError("未知账号或有效期无效")
        payload = f"{actor}:{int(time()) + int(ttl)}:{secrets.token_hex(16)}".encode()
        signature = hmac.digest(self.key, payload, "sha256")
        return urlsafe_b64encode(signature + payload).decode("ascii")

    def login(self, actor, password):
        record = self.users.get(actor)
        if record is None or len(password) > 1024:
            return None
        salt, expected = record
        if not hmac.compare_digest(password_hash(password, salt), expected):
            return None
        return self.issue_token(actor)

    def identify(self, token):
        if not isinstance(token, str) or len(token) > 256:
            return None
        try:
            raw = urlsafe_b64decode(token.encode("ascii"))
            signature, payload = raw[:32], raw[32:]
            if not hmac.compare_digest(signature, hmac.digest(self.key, payload, "sha256")):
                return None
            actor, expires, _ = payload.decode("ascii").split(":")
            if actor in self.users and int(expires) > time():
                return actor
        except (UnicodeError, ValueError):
            return None
        return None


def main():
    parser = argparse.ArgumentParser(description="初始化发运人、收货人和访客的演示账号")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    if (args.data_dir / "accounts.json").exists():
        parser.exit(1, "账号已初始化。\n")
    passwords = {actor: getpass(f"{label} {actor} 密码：") for actor, label in ROLES.items()}
    try:
        create_accounts(args.data_dir, passwords)
    except (OSError, ValueError) as error:
        parser.exit(1, f"初始化失败：{error}\n")
    print(f"账号已写入 {args.data_dir / 'accounts.json'}")


if __name__ == "__main__":
    main()
