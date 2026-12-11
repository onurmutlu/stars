"""Moving a bot's paying customers to Stars without taking anything away from them.

A bot that sold access with a card provider (ЮKassa, Robokassa, Stripe, iyzico…) has customers who
already paid for a period. Telegram now allows only Stars for digital goods in bots, so the seller
switches to Stars, but those people must keep what they paid for. The seller exports them from the
old system as a table:

    user_id;product;until
    123456789;vip-club;2027-01-15
    987654321;rehber;                 (empty "until" = lifetime, one-time products only)

Each row becomes an imported grant: the person has access until that day, gets the usual reminder
three days before it ends with a button to continue in Stars, and loses channel access when it ends
(unless they renewed). Imported grants carry 0 Stars: they never count as sales, stock or reviews.

Accepted columns (header names, any order, separated by ';', ',' or tab):
    user / user_id / telegram_id / id         Telegram numeric user id, or @username of someone who
                                              already talked to this bot (required)
    product / product_id / urun               product id in this shop (required)
    until / expires / paid_until / bitis      YYYY-MM-DD, DD.MM.YYYY, "YYYY-MM-DD HH:MM" or a Unix time
    days / gun                                 alternatively: days left from today
"""
from __future__ import annotations

import csv
import io
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime

MAX_ROWS = 5000
USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")

USER_COLUMNS = ("user", "user_id", "userid", "telegram_id", "tg_id", "id", "kullanici")
PRODUCT_COLUMNS = ("product", "product_id", "urun", "ürün", "sku")
UNTIL_COLUMNS = ("until", "expires", "expires_at", "paid_until", "bitis", "bitiş", "end", "date")
DAYS_COLUMNS = ("days", "days_left", "gun", "gün")


@dataclass(frozen=True)
class Grant:
    line: int
    user: int | None  # None: look the person up by username among the bot's contacts
    product: str
    until: float | None  # None: lifetime (one-time products only)
    username: str | None = None


class MigrationError(ValueError):
    pass


def _until(value: str, now: float) -> float | None:
    value = value.strip()
    if not value:
        return None
    if value.isdigit() and len(value) >= 9:  # Unix seconds (or milliseconds)
        number = int(value)
        return number / 1000 if number > 10**11 else float(number)
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y"):
        try:
            moment = datetime.strptime(value[:19] if "T" in value else value, fmt)
        except ValueError:
            continue
        if fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
            moment = moment.replace(hour=23, minute=59, second=59)  # a paid day lasts until its end
        return moment.timestamp()
    raise MigrationError(f"tarih anlaşılamadı: '{value}' (2027-01-15 ya da 15.01.2027 yaz)")


def _column(header: list[str], names: tuple[str, ...]) -> int | None:
    for index, name in enumerate(header):
        if name.strip().lower().lstrip("﻿") in names:
            return index
    return None


def parse(text: str, now: float | None = None) -> tuple[list[Grant], list[str]]:
    """Rows of the table -> grants, and one readable error per bad line (the good lines still count)."""
    now = time.time() if now is None else now
    text = (text or "").strip()
    if not text:
        raise MigrationError("Tablo boş.")
    first = text.splitlines()[0]
    delimiter = max((";", ",", "\t"), key=first.count)
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    header = [h.strip().lower() for h in rows[0]]
    user_col, product_col = _column(header, USER_COLUMNS), _column(header, PRODUCT_COLUMNS)
    until_col, days_col = _column(header, UNTIL_COLUMNS), _column(header, DAYS_COLUMNS)
    if user_col is None or product_col is None:
        raise MigrationError("İlk satır başlık olmalı ve en az 'user_id' ile 'product' sütunlarını içermeli "
                           "(ayrıca 'until' ya da 'days').")
    if len(rows) - 1 > MAX_ROWS:
        raise MigrationError(f"Tek seferde en fazla {MAX_ROWS} satır. Tabloyu böl.")

    grants, errors, seen = [], [], set()
    for line, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        cell = lambda col: row[col].strip() if col is not None and col < len(row) else ""  # noqa: E731
        try:
            raw_user = cell(user_col)
            username = None
            if raw_user.lstrip("@").isdigit():
                raw_user = raw_user.lstrip("@")
            elif USERNAME.fullmatch(raw_user.lstrip("@")):
                username = raw_user.lstrip("@").lower()
            else:
                raise MigrationError(f"kullanıcı anlaşılamadı: '{raw_user}' (sayısal Telegram ID ya da @kullaniciadi)")
            product = cell(product_col)
            if not product:
                raise MigrationError("ürün boş")
            until = _until(cell(until_col), now) if until_col is not None else None
            if until is None and days_col is not None and cell(days_col):
                days = cell(days_col)
                if not days.isdigit() or not 0 < int(days) <= 3650:
                    raise MigrationError(f"gün 1–3650 arası olmalı: '{days}'")
                until = now + int(days) * 86400
            if until is not None and until <= now:
                raise MigrationError("bitiş tarihi geçmiş: bu kişinin ödediği süre zaten bitmiş")
            key = (username or int(raw_user), product)
            if key in seen:
                raise MigrationError("aynı kişi ve ürün tabloda iki kez var")
            seen.add(key)
            grants.append(Grant(line, None if username else int(raw_user), product, until, username))
        except MigrationError as exc:
            errors.append(f"Satır {line}: {exc}")
    return grants, errors


def days_left(until: float, now: float) -> int:
    return max(1, math.ceil((until - now) / 86400))
