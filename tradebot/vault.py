"""Шифрованное хранение ключей Bybit в базе (Fernet, AES-128-CBC + HMAC).

Ключ шифрования берётся из переменной VAULT_KEY (сгенерировать: python -m tradebot.vault).
Без VAULT_KEY сохранять ключи через Mini App нельзя: тогда используйте переменные окружения."""
from __future__ import annotations

import os

from cryptography.fernet import Fernet, InvalidToken

from .journal import Journal


class Vault:
    def __init__(self, j: Journal, key: str | None = None):
        self.j = j
        k = key if key is not None else os.environ.get("VAULT_KEY", "")
        self.f = Fernet(k.encode()) if k else None

    @property
    def enabled(self) -> bool:
        return self.f is not None

    def put(self, name: str, value: str) -> None:
        if not self.f:
            raise RuntimeError("VAULT_KEY не задан: хранить секреты в базе нельзя")
        self.j.set(f"vault:{name}", self.f.encrypt(value.encode()).decode())

    def get(self, name: str) -> str | None:
        raw = self.j.get(f"vault:{name}")
        if not raw or not self.f:
            return None
        try:
            return self.f.decrypt(raw.encode()).decode()
        except InvalidToken:
            return None

    def delete(self, name: str) -> None:
        self.j.set(f"vault:{name}", None)


if __name__ == "__main__":
    print(Fernet.generate_key().decode())
