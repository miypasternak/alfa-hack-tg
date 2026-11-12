"""Сборка набора корневых сертификатов с «Russian Trusted Root CA» (нужен для GigaChat API).

Запускается при сборке образа и при старте контейнера:
  1. берёт стандартный набор (certifi);
  2. добавляет сертификаты НУЦ Минцифры — из каталога certs/ проекта, а если там пусто,
     скачивает с официального сайта (gu-st.ru, ссылки со страницы gosuslugi.ru/crt);
  3. пишет итог в /app/ca-bundle.pem (путь передаётся SDK GigaChat).
Ошибка скачивания не ломает сборку: бот работает без LLM или с GIGACHAT_VERIFY_SSL=false.
"""
from __future__ import annotations

import ssl
import sys
import urllib.request
from pathlib import Path

import certifi

URLS = [
    "https://gu-st.ru/content/Other/doc/russian_trusted_root_ca.cer",
    "https://gu-st.ru/content/Other/doc/russian_trusted_sub_ca.cer",
]
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/app/ca-bundle.pem")
LOCAL = Path(sys.argv[2] if len(sys.argv) > 2 else "/app/certs")


def to_pem(data: bytes) -> str | None:
    text = data.decode("ascii", "ignore")
    if "BEGIN CERTIFICATE" in text:
        return text.strip() + "\n"
    try:
        return ssl.DER_cert_to_PEM_cert(data)
    except Exception:
        return None


def main() -> None:
    extra: list[str] = []
    for path in sorted(LOCAL.glob("*")) if LOCAL.is_dir() else []:
        if path.suffix.lower() in {".cer", ".crt", ".pem"}:
            pem = to_pem(path.read_bytes())
            if pem:
                extra.append(pem)
                print(f"[ca] добавлен сертификат из {path.name}")
    if not extra:
        for url in URLS:
            try:
                with urllib.request.urlopen(url, timeout=20) as resp:
                    pem = to_pem(resp.read())
                if pem:
                    extra.append(pem)
                    print(f"[ca] скачан {url.rsplit('/', 1)[-1]}")
            except Exception as exc:
                print(f"[ca] не удалось скачать {url}: {exc}")
    OUT.write_text(Path(certifi.where()).read_text() + "\n" + "\n".join(extra), encoding="utf-8")
    status = "с сертификатами НУЦ Минцифры" if extra else "БЕЗ сертификатов НУЦ Минцифры (GigaChat может не подключиться)"
    print(f"[ca] набор сертификатов записан в {OUT} — {status}")


if __name__ == "__main__":
    main()
