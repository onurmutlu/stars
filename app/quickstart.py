"""Quick start: a new seller picks what they sell, and one call opens a working shop.

The wizard in the seller panel asks four things (what, name, price, what the buyer gets)
plus a support contact. From that we build the first product, fill the /paysupport and
/terms texts Telegram requires, and open sales. Everything stays editable in the panel.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import ConfigError, PRODUCT_ID


@dataclass(frozen=True)
class Template:
    key: str
    emoji: str
    label: str
    hint: str                 # one line under the choice in the wizard
    title: str                # default product title
    description: str          # default product description (shown on the invoice)
    stars: int                # suggested price
    prices: tuple[int, ...]   # quick price buttons in the wizard
    kind: str = "one_time"
    content_label: str = "Alıcı ödeyince ne alacak?"
    content_placeholder: str = ""
    ask: str | None = None
    flexible: bool = False
    channel: bool = False     # offer the shop bot's channels: paid members get one-time invite links
    terms: str = ""


TEMPLATES: dict[str, Template] = {t.key: t for t in (
    Template(
        "vip", "👑", "VIP kanal / grup", "Aylık abonelik, süresi biten otomatik çıkar",
        "VIP Kanal", "Özel kanala aylık erişim. Her 30 günde otomatik yenilenir, istediğin an iptal edebilirsin.",
        250, (100, 250, 500, 1000), kind="subscription",
        content_label="Hoş geldin mesajı ya da davet linki",
        content_placeholder="Hoş geldin! Kanal kuralları sabit mesajda.",
        channel=True,
        terms="Aylık abonelik, Telegram Stars ile 30 günde bir yenilenir. İptal: Telegram → Ayarlar → Stars. "
              "Abonelik bitince kanal erişimi kapanır. Ödeme sorunları için /paysupport.",
    ),
    Template(
        "dijital", "📄", "Dijital ürün", "PDF, şablon, preset, e-kitap, kod",
        "Dijital Rehber", "Ödemeden hemen sonra teslim edilen dijital ürün.",
        100, (50, 100, 250, 500),
        content_label="İndirme linki ya da içerik",
        content_placeholder="https://drive.google.com/... (ya da dosyayı sonra bota /dosya ile gönder)",
        terms="Dijital ürün, ödemeden hemen sonra teslim edilir. Teslim edilemeyen ya da açıklamaya uymayan ürünlerde "
              "7 gün içinde /paysupport ile iade istenebilir.",
    ),
    Template(
        "kurs", "🎓", "Kurs / eğitim", "Video serisi, ders notları, özel içerik",
        "Mini Kurs", "Kurs içeriğine ömür boyu erişim.",
        500, (250, 500, 1000, 2500),
        content_label="Kurs linki ya da ilk ders",
        content_placeholder="Derslere buradan ulaş: https://...",
        terms="Dijital eğitim içeriği, ödemeden sonra erişime açılır. İçeriğin büyük kısmı açılmadan 7 gün içinde "
              "/paysupport ile iade istenebilir.",
    ),
    Template(
        "danisma", "📅", "Danışmanlık / randevu", "Birebir görüşme, analiz, özel hizmet",
        "Birebir Görüşme", "30 dakikalık birebir online görüşme.",
        750, (250, 500, 750, 1500),
        content_label="Ödemeden sonra alıcıya ne yazalım?",
        content_placeholder="Teşekkürler! 24 saat içinde sana yazıp saati netleştireceğim.",
        ask="Hangi gün ve saatler uygun?",
        terms="Hizmet, ödemeden sonra birlikte belirlenen zamanda verilir. Görüşmeden 24 saat öncesine kadar "
              "/paysupport ile iptal ve iade istenebilir.",
    ),
    Template(
        "destek", "💛", "Destek / bağış", "Takipçilerin istediği kadar destek olsun",
        "Destek Ol", "İçerik üretimime destek ol. Tutarı sen seç.",
        50, (25, 50, 100, 250), flexible=True,
        content_label="Teşekkür mesajı",
        content_placeholder="Desteğin için çok teşekkürler 💛",
        terms="Gönüllü destek ödemesidir, karşılığında ürün teslim edilmez. Hatalı ödemeler için /paysupport.",
    ),
)}


def public_templates() -> list[dict]:
    return [{"key": t.key, "emoji": t.emoji, "label": t.label, "hint": t.hint, "title": t.title,
             "description": t.description, "stars": t.stars, "prices": list(t.prices), "kind": t.kind,
             "content_label": t.content_label, "content_placeholder": t.content_placeholder,
             "channel": t.channel, "flexible": t.flexible, "ask": t.ask} for t in TEMPLATES.values()]


def support_text(contact: str) -> str:
    contact = (contact or "").strip()
    if not contact:
        raise ConfigError("Alıcıların sana ulaşacağı bir iletişim yaz (ör. @kullaniciadi ya da e-posta).")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", contact):
        contact = "@" + contact  # a bare username is the common case
    if len(contact) > 200:
        raise ConfigError("İletişim bilgisi en fazla 200 karakter olabilir.")
    return f"Ödeme ve teslimat sorunları için bana yaz: {contact}\nİade gerekiyorsa ödeme numaranı da ekle."


def _free_id(base: str, taken: set[str]) -> str:
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def build_product(template_key: str, title: str | None, stars, content: str | None,
                  channel_id=None, taken: set[str] = frozenset()) -> dict:
    """The first product as the panel's product JSON; validation is left to Registry.save_product."""
    template = TEMPLATES.get(template_key)
    if not template:
        raise ConfigError("Bilinmeyen mağaza türü.")
    content = (content or "").strip()
    if not content:
        if template.channel and channel_id:
            content = "Hoş geldin! Davet linkin bu mesajla birlikte geliyor."
        else:
            raise ConfigError(f"'{template.content_label}' alanını doldur.")
    product_id = _free_id(template.key, set(taken))
    assert PRODUCT_ID.match(product_id)
    return {
        "id": product_id,
        "title": (title or "").strip() or template.title,
        "description": template.description,
        "stars": stars if stars is not None else template.stars,
        "kind": template.kind,
        "content": content,
        "ask": template.ask,
        "flexible": template.flexible,
        "channel_id": channel_id if template.channel else None,
    }
