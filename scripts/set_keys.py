#!/usr/bin/env python3
"""Asks the owner for the lead agent's keys, hidden, and writes them to its .env."""

import getpass
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request

APP = os.environ.get("LEADGEN_DIR", "/opt/clientScrapper")
ENV = os.path.join(APP, ".env")
BACKUP_KEY = os.path.join(APP, "secrets", "backup-key.txt")
API = os.environ.get("LEADGEN_TG", "https://api.telegram.org")
ASKED = [
    ("ANTHROPIC_API_KEY", "AI kaliti (sk-ant- bilan boshlanadi)", r"sk-ant-\S{20,}"),
    (
        "ASSISTANT_BOT_TOKEN",
        "GSR Lead_GEN bot tokeni (BotFather'dan)",
        r"\d{6,}:[\w-]{30,}",
    ),
    ("TELETHON_API_ID", "Telegram api_id (my.telegram.org, faqat raqam)", r"\d{4,12}"),
    (
        "TELETHON_API_HASH",
        "Telegram api_hash (my.telegram.org, 32 belgi)",
        r"[0-9a-f]{32}",
    ),
    (
        "TELETHON_SESSION",
        "Oʻquvchi akkaunt seansi (hozir boʻlmasa, Enter)",
        r"[\w=-]{200,}",
    ),
]


def held():
    out = {}
    with open(ENV, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"([A-Z_]+)=(.*)", line.rstrip("\n"))
            if m:
                out[m.group(1)] = m.group(2).strip()
    return out


def write(values):
    with open(ENV, encoding="utf-8") as f:
        lines = f.read().split("\n")
    left = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0]
        if key in left and "=" in line:
            lines[i] = f"{key}={left.pop(key)}"
    lines += [f"{k}={v}" for k, v in left.items()]
    fd, tmp = tempfile.mkstemp(dir=APP, prefix=".env.")  # mode 600
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.replace(tmp, ENV)


def telegram(token, method):
    try:
        with urllib.request.urlopen(f"{API}/bot{token}/{method}", timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"ok": False, "code": e.code}
    except Exception:
        return {"ok": False, "code": 0}


def owner(token):
    me = telegram(token, "getMe")
    if not me.get("ok"):
        print(
            "  ⚠️ Telegram bu tokenni qabul qilmadi. "
            "Skriptni qayta ishga tushirib, tokenni qayta kiriting."
        )
        return None
    print(f"  ✅ Bot topildi: @{me['result'].get('username')}")
    got = telegram(token, "getUpdates")
    if got.get("code") == 409:
        print("  ⚠️ Bu bot boshqa serverda ham ishlayapti! Buni Claude'ga ayting.")
        return None
    people = {}
    for u in got.get("result") or []:
        m = u.get("message") or {}
        if (m.get("chat") or {}).get("type") == "private":
            people[m["from"]["id"]] = m["from"]
    for uid, p in people.items():
        name = " ".join(filter(None, [p.get("first_name"), p.get("last_name")]))
        if input(
            f"  Botga yozgan odam: {name} "
            f"(@{p.get('username') or '-'}). Bu sizmi? (ha/yoʻq): "
        ).strip().lower() in ("ha", "h"):
            return str(uid)
    print("  Botga /start yuboring, keyin shu buyruqni qayta ishga tushiring.")
    return None


def main():
    if not os.path.exists(ENV):
        sys.exit(f"{ENV} topilmadi.")
    now, new = held(), {}
    print(
        "Kalitlar ekranda koʻrinmaydi. "
        "Nusxani qoʻyish uchun oʻng tugmani bosing, keyin Enter.\n"
    )
    for key, label, shape in ASKED:
        kept = " [bor, oʻzgarmasa Enter]" if now.get(key) else ""
        while True:
            value = getpass.getpass(f"{label}{kept}: ").strip().strip("\"'")
            if value.startswith(key + "="):
                value = value[len(key) + 1 :]
            if not value:
                print("  oʻzgarmadi" if kept else "  boʻsh qoldi")
                break
            if re.fullmatch(shape, value):
                new[key] = value
                print("  ✅ qabul qilindi")
                break
            print("  Bu kalitga oʻxshamaydi, qaytadan kiriting (yoki Enter).")
    token = new.get("ASSISTANT_BOT_TOKEN") or now.get("ASSISTANT_BOT_TOKEN")
    if token and not now.get("OWNER_TELEGRAM_ID"):
        uid = owner(token)
        if uid:
            new["OWNER_TELEGRAM_ID"] = uid
    if not os.path.exists(BACKUP_KEY):
        while True:
            value = getpass.getpass(
                "Eski zaxira kaliti (AGE-SECRET-KEY-…, yoʻq boʻlsa Enter): "
            ).strip()
            if not value:
                print("  boʻsh qoldi")
                break
            m = re.search(r"AGE-SECRET-KEY-1[0-9A-Z]{50,}", value)
            if m:
                os.makedirs(os.path.dirname(BACKUP_KEY), exist_ok=True)
                fd = os.open(BACKUP_KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(m.group(0) + "\n")
                print("  ✅ qabul qilindi")
                break
            print("  Bu zaxira kalitiga oʻxshamaydi.")
    if new:
        write(new)
    now = held()
    print("\nHolat:")
    for key in [k for k, *_ in ASKED] + ["OWNER_TELEGRAM_ID"]:
        print(f"  {'✅' if now.get(key) else '❌'} {key}")
    print(f"  {'✅' if os.path.exists(BACKUP_KEY) else '❌'} zaxira kaliti")
    print("\nTugadi. Claude'ga «kiritdim» deb yozing.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nToʻxtatildi, hech narsa yozilmadi.")
