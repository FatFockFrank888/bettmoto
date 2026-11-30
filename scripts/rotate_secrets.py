"""Byter WEBHOOK_SHARED_SECRET och TAKE_SECRET (se src/sheets_sync/apps_script/SETUP.md, etapp 3).

    python scripts/rotate_secrets.py               # nya slumpvärden i .env (skrivs aldrig ut)
    python scripts/rotate_secrets.py --push-github # läser .env och sätter GitHub Secrets via gh

Körs av användaren själv - värdena visas aldrig i terminalen. Mellan steg 1 och 2 ska de nya
värdena läggas in i Apps Scripts Script Properties (SHARED_SECRET / TAKE_SECRET) och en ny version
deployas, annars avvisar Apps Script anropen från GitHub Actions.
"""
from __future__ import annotations

import re
import secrets
import subprocess
import sys
from pathlib import Path

ENV = Path(__file__).resolve().parents[1] / ".env"
REPO = "FatFockFrank888/bettmoto"
KEYS = {"WEBHOOK_SHARED_SECRET": 32, "TAKE_SECRET": 24}


def rotate() -> None:
    text = ENV.read_text(encoding="utf-8")
    for key, nbytes in KEYS.items():
        text, n = re.subn(rf"^{key}=.*$", f"{key}={secrets.token_urlsafe(nbytes)}", text, flags=re.M)
        if n == 0:
            text = text.rstrip("\n") + f"\n{key}={secrets.token_urlsafe(nbytes)}\n"
        print(f"{key}: nytt värde skrivet till .env")
    ENV.write_text(text, encoding="utf-8")


def push_github() -> None:
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", ENV.read_text(encoding="utf-8"), flags=re.M))
    for key in KEYS:
        if not values.get(key):
            sys.exit(f"{key} saknas i .env - kör först utan --push-github.")
        result = subprocess.run(["gh", "secret", "set", key, "--repo", REPO], input=values[key], text=True)
        print(f"{key}: {'satt i GitHub' if result.returncode == 0 else 'MISSLYCKADES'}")


if __name__ == "__main__":
    push_github() if "--push-github" in sys.argv else rotate()
