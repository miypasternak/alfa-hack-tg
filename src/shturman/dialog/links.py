"""Ссылки в ответах: только платформа и официальные госресурсы.

Организаторы запретили уводить пользователей на сайты конкурентов, поэтому:
  • ссылки в ответ подставляет код (из каталога и этого списка), а не модель;
  • любые адреса в тексте, сгенерированном моделью, вырезаются;
  • каждая ссылка перед отправкой проверяется по белому списку доменов.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from ..core.settings import Settings

OFFICIAL_DOMAINS = {"nalog.gov.ru", "www.nalog.gov.ru", "gosuslugi.ru", "www.gosuslugi.ru", "sfr.gov.ru",
                    "www.sfr.gov.ru", "xn--l1agf.xn--p1ai", "мсп.рф"}

# Официальные источники по темам — для сценария «в материалах платформы ответа нет».
OFFICIAL_SOURCES = [
    (re.compile(r"налог|взнос|декларац|отч[её]т|енп|енс|ндфл|ндс|усн|патент|самозанят|касс", re.I),
     "Федеральная налоговая служба", "https://www.nalog.gov.ru/"),
    (re.compile(r"зарегистр|регистрац|открыть ип|открыть ооо|закрыть ип|ликвидац", re.I),
     "ФНС: регистрация бизнеса", "https://www.nalog.gov.ru/"),
    (re.compile(r"пенси|больничн|декрет|страхов\w* (стаж|случа)|соцфонд|сфр", re.I),
     "Социальный фонд России", "https://sfr.gov.ru/"),
    (re.compile(r"субсиди|господдерж|грант|льготн\w* кредит|поддержк\w* (бизнес|мсп)", re.I),
     "Цифровая платформа МСП", "https://xn--l1agf.xn--p1ai/"),
]

_URL = re.compile(r"(https?://|www\.)\S+", re.I)


def allowed(url: str | None, settings: Settings) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    platform = (urlparse(settings.env.platform_base_url).hostname or "").lower()
    stand = (urlparse(settings.env.public_base_url).hostname or "").lower()
    if stand and host == stand and urlparse(url).path.startswith("/r/"):
        return True  # учёт перехода на нашем стенде, дальше — сразу на платформу
    return host == platform or host in OFFICIAL_DOMAINS


def strip_urls(text: str) -> str:
    """Убирает адреса из текста модели: ссылки в ответ добавляет только код."""
    return re.sub(r"\(\s*\)", "", _URL.sub("", text))


def official_for(query: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for pattern, title, url in OFFICIAL_SOURCES:
        if pattern.search(query) and all(x["url"] != url for x in out):
            out.append({"title": title, "url": url})
    return out[:2]
