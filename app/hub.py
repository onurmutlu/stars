"""Hub: one server that runs ready Stars shops for many Telegram bots.

    uvicorn app.hub:app --factory --port 8000

Routes
  /s/{slug}/                 buyer Mini App of a tenant shop (same UI as the single-shop kit)
  /s/{slug}/api/*            its API, authenticated with initData signed by THAT tenant's bot
  /t/{tenant_id}/webhook     Telegram webhook of a tenant bot (per-tenant secret)
  /panel/                    seller panel Mini App, opened from the hub bot
  /panel/api/*               panel API, authenticated with initData signed by the hub bot
  /hub/webhook               webhook of the hub bot: onboarding commands and plan billing

Two connection modes for a tenant bot
  standalone  the bot is used only as a shop; the hub sets its webhook, menu button and commands.
  forward     the bot already has a backend. The hub takes over the webhook, keeps the shop's own
              updates (its invoices, payments, refunds and /magaza, /orders, /paysupport, /terms)
              and forwards every other update unchanged to the previous webhook URL. Menu button
              and commands are left alone. Deleting the shop restores the previous webhook.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import time
from pathlib import Path
from typing import Awaitable, Callable

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import initdata, assets, quickstart
from .config import ConfigError, Product, Settings, validate_product
from .shop import ShopError, StarsShop, process_update
from .store import Store
from .telegram import BotAPI, TelegramError
from .tenants import TOKEN_RE, HubSettings, Registry, public_tenant

log = logging.getLogger("stars_hub")
ROOT = Path(__file__).resolve().parents[1]
WEBAPP_DIR = ROOT / "webapp"
PANEL_DIR = ROOT / "panel"

SHOP_UPDATES = ["message", "pre_checkout_query", "my_chat_member", "subscription"]
FORWARD_SHOP_UPDATES = ["message", "pre_checkout_query", "subscription"]
# bump when the webhook settings above change: running shops are re-pointed once at startup
SYNC_VERSION = 2  # a forwarded bot keeps its own update set otherwise
SHOP_COMMANDS = [
    {"command": "start", "description": "Mağazayı aç"},
    {"command": "orders", "description": "Satın aldıklarımı yeniden gönder"},
    {"command": "paysupport", "description": "Ödeme desteği"},
    {"command": "terms", "description": "Satış koşulları"},
]
HUB_COMMANDS = [
    {"command": "start", "description": "Paneli aç"},
    {"command": "yenimagaza", "description": "Botuna mağaza bağla"},
    {"command": "magazalarim", "description": "Mağazalarım"},
    {"command": "plan", "description": "Planım"},
    {"command": "paysupport", "description": "Ödeme desteği"},
    {"command": "terms", "description": "Koşullar"},
]
# In forward mode these commands stay with the shop; everything else goes to the bot's own backend.
FORWARD_MODE_SHOP_COMMANDS = {"/magaza", "/shop", "/orders", "/paysupport", "/terms", "/durdur", "/baslat", "/davet"}
SHOP_START_PREFIXES = ("p_", "kod_", "ref_", "gift_")
# owner commands a forwarded bot still sends to the shop
OWNER_SHOP_COMMANDS = {"/paylas", "/foto", "/rapor", "/yorumlar", "/kaynaklar", "/issues", "/dosya", "/musteriler", "/admin", "/yonetim", "/kod", "/duyuru", "/duyuru_onay",
                       "/duyuru_iptal"}
PRO_ID = "pro"

ApiFactory = Callable[[str], Callable[..., Awaitable]]
Forwarder = Callable[[str, str | None, dict], Awaitable[None]]


class NeedsConfirmation(ShopError):
    def __init__(self, webhook_url: str):
        super().__init__("Bu botun zaten bir sunucusu (webhook) var.", 409)
        self.webhook_url = webhook_url


def _command(text: str) -> tuple[str, str]:
    command, _, argument = (text or "").strip().partition(" ")
    return command.split("@")[0].lower(), argument.strip()


class Hub:
    def __init__(self, settings: HubSettings, registry: Registry, api_factory: ApiFactory,
                 forwarder: Forwarder, billing_store: Store | None = None, store_factory=None):
        self.settings, self.registry = settings, registry
        self.api_factory, self.forwarder = api_factory, forwarder
        self.store_factory = store_factory or (lambda tenant_id: Store(registry.store_path(tenant_id)))
        self.hub_api = api_factory(settings.bot_token)
        self._apis: dict[str, tuple[str, Callable]] = {}
        self._stores: dict[str, Store] = {}
        self.failures: dict[str, dict[int, int]] = {}
        self.hub_bot_id = int(settings.bot_token.split(":")[0])
        billing_settings = Settings(
            bot_token=settings.bot_token, webhook_secret=settings.webhook_secret,
            webapp_url=f"{settings.base_url}/panel", support_text=settings.support_text,
            terms_text=settings.terms_text, shop_name=settings.name, sales_enabled=settings.billing_enabled,
            admin_ids=settings.admin_ids, init_data_max_age=settings.init_data_max_age)
        pro = Product(PRO_ID, "Mağaza Lisansı (Pro)", f"{settings.pro_shops} mağaza, mağaza başına {settings.pro_products} ürün, "
                      "markasız vitrin. 30 günde bir otomatik uzar.", settings.pro_stars,
                      f"Lisansın aktif 🎉 Panel: {settings.base_url}/panel", kind="subscription")
        self.billing = StarsShop(self.hub_api, billing_settings, {PRO_ID: pro},
                                 billing_store or Store(Path(settings.data_dir) / "billing.sqlite3"))

    # ------------------------------------------------------------------ plans
    def pro_until(self, owner: int) -> float | None:
        store = self.billing.store
        until = [store.access_until(o) for o in store.paid_orders(owner)
                 if o["product"] == PRO_ID and store.has_access(o)]
        return max((u for u in until if u), default=None)

    def plan(self, owner: int):
        return self.registry.plan(owner, self.pro_until(owner))

    # ------------------------------------------------------------------ tenant runtime
    def api_for(self, tenant) -> Callable:
        token = self.registry.token(tenant)
        cached = self._apis.get(tenant["id"])
        if not cached or cached[0] != token:
            self._apis[tenant["id"]] = (token, self.api_factory(token))
        return self._apis[tenant["id"]][1]

    def store_for(self, tenant_id: str) -> Store:
        if tenant_id not in self._stores:
            self._stores[tenant_id] = self.store_factory(tenant_id)
        return self._stores[tenant_id]

    def shop(self, tenant) -> StarsShop:
        """A StarsShop for the tenant's current settings and plan. Cheap: no network, two queries."""
        products = self.registry.catalog(tenant["id"], self.plan(tenant["owner"]).max_products)
        return StarsShop(self.api_for(tenant), self.registry.shop_settings(tenant), products,
                         self.store_for(tenant["id"]))

    def owned_tenant(self, owner: int, tenant_id: str):
        tenant = self.registry.tenant(tenant_id)
        if not tenant or tenant["owner"] != owner or tenant["status"] == "deleted":
            raise ShopError("Mağaza bulunamadı.", 404)
        return tenant

    # ------------------------------------------------------------------ onboarding
    async def connect(self, owner: int, token: str, confirm_forward: bool = False,
                      forward_secret: str | None = None):
        token = (token or "").strip()
        if not TOKEN_RE.match(token):
            raise ShopError("Bu bir bot token'ına benzemiyor. @BotFather'dan aldığın token'ı olduğu gibi yapıştır.")
        if token.split(":")[0] == str(self.hub_bot_id):
            raise ShopError("Bu, platformun kendi botu. Kendi botunun token'ını gönder.")
        api = self.api_factory(token)
        try:
            bot = await api("getMe")
        except TelegramError:
            raise ShopError("Telegram bu token'ı kabul etmedi. @BotFather'dan güncel token'ı al.") from None
        self.registry.ensure_owner(owner)
        existing = self.registry.by_bot(bot["id"])
        if existing and existing["owner"] != owner:
            raise ShopError("Bu bot başka bir hesaba bağlı. Botun sahibiysen destekle iletişime geç.", 409)
        if not existing or existing["status"] == "deleted":
            plan = self.plan(owner)
            if len(self.registry.tenants_of(owner)) >= plan.max_shops:
                raise ShopError(f"Planın en fazla {plan.max_shops} mağazaya izin veriyor. Daha fazlası için Pro'ya geç.", 402)

        forward = None
        if not existing or not existing["forward_url"]:
            info = await api("getWebhookInfo")
            url = info.get("url") or ""
            if url and not url.startswith(f"{self.settings.base_url}/t/"):
                if not confirm_forward:
                    raise NeedsConfirmation(url)
                forward = {"forward_url": url, "forward_secret": forward_secret,
                           "forward_updates": info.get("allowed_updates") or []}

        tenant = self.registry.reconnect(existing, token, bot) if existing else self.registry.create(owner, token, bot)
        if forward:
            tenant = self.registry.update(tenant["id"], **forward)
        self._apis.pop(tenant["id"], None)
        await self.sync(tenant)
        return self.registry.tenant(tenant["id"])

    async def sync(self, tenant) -> bool:
        """Point the tenant bot at this hub. Errors are stored for the panel, not raised."""
        api = self.api_for(tenant)
        try:
            if tenant["forward_url"]:
                previous = json.loads(tenant["forward_updates"] or "[]")
                allowed = sorted(set(previous) | set(FORWARD_SHOP_UPDATES)) if previous else []
                await api("setWebhook", url=self.settings.webhook_url(tenant["id"]),
                          secret_token=tenant["webhook_secret"], allowed_updates=allowed)
            else:
                await api("setWebhook", url=self.settings.webhook_url(tenant["id"]),
                          secret_token=tenant["webhook_secret"], allowed_updates=SHOP_UPDATES)
                await api("setChatMenuButton", menu_button={
                    "type": "web_app", "text": "Mağaza", "web_app": {"url": self.settings.shop_url(tenant["username"])}})
                await api("setMyCommands", commands=SHOP_COMMANDS)
        except TelegramError as exc:
            self.registry.update(tenant["id"], last_sync=time.time(), last_sync_error=exc.description[:300])
            log.warning("Kiracı %s Telegram'a bağlanamadı: %s", tenant["id"], exc.description)
            return False
        self.registry.update(tenant["id"], last_sync=time.time(), last_sync_error=None, sync_version=SYNC_VERSION)
        return True

    async def resync_outdated(self) -> int:
        """Shops whose webhook was set by an older version (e.g. without subscription updates)."""
        count = 0
        for tenant in self.registry.all():
            if tenant["status"] == "active" and (tenant["sync_version"] or 0) < SYNC_VERSION:
                count += await self.sync(tenant)
        return count

    async def remove(self, tenant) -> None:
        """Stop the shop. Payment records are kept for refunds; a forwarded bot gets its old webhook back."""
        api = self.api_for(tenant)
        with contextlib.suppress(TelegramError):
            if tenant["forward_url"]:
                kwargs = {"url": tenant["forward_url"],
                          "allowed_updates": json.loads(tenant["forward_updates"] or "[]")}
                if tenant["forward_secret"]:
                    kwargs["secret_token"] = tenant["forward_secret"]
                await api("setWebhook", **kwargs)
            else:
                await api("deleteWebhook")
                await api("setChatMenuButton", menu_button={"type": "default"})
        self.registry.update(tenant["id"], status="deleted", sales_enabled=False)

    # ------------------------------------------------------------------ tenant updates
    def _belongs_to_shop(self, tenant, store: Store, update: dict) -> bool:
        query = update.get("pre_checkout_query") or update.get("subscription")
        if query:
            return store.order(query.get("invoice_payload", "")) is not None
        message = update.get("message")
        if not message:
            return False
        if message.get("successful_payment"):
            return store.order(message["successful_payment"].get("invoice_payload", "")) is not None
        if message.get("refunded_payment"):
            return store.payment(message["refunded_payment"].get("telegram_payment_charge_id", "")) is not None
        text = message.get("text") or message.get("caption") or ""
        if message.get("chat", {}).get("type") != "private" or not text:
            return False
        command, argument = _command(text)
        if command in FORWARD_MODE_SHOP_COMMANDS:
            return True
        if command == "/start" and argument.lower().startswith(SHOP_START_PREFIXES):
            return True  # shop links: product, campaign, invite, gift
        sender = (message.get("from") or {}).get("id")
        if sender == tenant["owner"]:
            return command in OWNER_SHOP_COMMANDS or (command == "/refund" and store.payment(argument) is not None)
        if sender in {h["user_id"] for h in self.registry.helpers(tenant["id"])}:
            return command in OWNER_SHOP_COMMANDS  # refunds stay with the owner
        return False

    async def tenant_update(self, tenant, update: dict) -> None:
        shop = self.shop(tenant)
        failures = self.failures.setdefault(tenant["id"], {})
        if not tenant["forward_url"] or self._belongs_to_shop(tenant, shop.store, update):
            await process_update(shop, update, failures)
        else:
            await self.forwarder(tenant["forward_url"], tenant["forward_secret"], update)

    # ------------------------------------------------------------------ hub bot
    async def hub_update(self, update: dict) -> None:
        if update.get("managed_bot"):
            await self._managed_bot(update["managed_bot"])
            return
        message = update.get("message") or {}
        sender = message.get("from") or {}
        text = message.get("text") or ""
        private = message.get("chat", {}).get("type") == "private" and not sender.get("is_bot")
        if private and text and not text.startswith("/") and TOKEN_RE.match(text.strip()):
            await self._token_message(sender["id"], message)
            return
        command, argument = _command(text)
        if private and text and command not in ("/paysupport", "/terms", "/orders", "/refund", "/issues"):
            await self._hub_command(sender["id"], command, argument)
            return
        await process_update(self.billing, update, self.failures.setdefault("__hub__", {}))

    async def _say(self, chat: int, text: str, panel_button: bool = True) -> None:
        extra = {"reply_markup": {"inline_keyboard": [[{"text": "🧰 Paneli aç",
                                                         "web_app": {"url": f"{self.settings.base_url}/panel"}}]]}} \
            if panel_button else {}
        await self.hub_api("sendMessage", chat_id=chat, text=text, **extra)

    async def _token_message(self, owner: int, message: dict) -> None:
        # The token should not stay in the chat history.
        with contextlib.suppress(Exception):
            await self.hub_api("deleteMessage", chat_id=message["chat"]["id"], message_id=message["message_id"])
        try:
            tenant = await self.connect(owner, message["text"])
        except NeedsConfirmation as exc:
            await self._say(owner, f"Bu botun zaten bir sunucusu var ({exc.webhook_url}).\n"
                                   "Mevcut botunu bozmamak için bağlantıyı panelden yap: mağaza güncellemelerini biz "
                                   "işleriz, geri kalanını kendi sunucuna aynen iletiriz.")
            return
        except ShopError as exc:
            await self._say(owner, f"❌ {exc}", panel_button=False)
            return
        warning = f"\n⚠️ Telegram ayarı tamamlanamadı: {tenant['last_sync_error']}" if tenant["last_sync_error"] else ""
        await self._say(owner, f"✅ @{tenant['username']} bağlandı (token mesajını sildim).\n"
                               f"Paneli aç, 'Hızlı kurulum' ile 1 dakikada ilk ürününü satışa çıkar.{warning}")

    async def _managed_bot(self, event: dict) -> None:
        """A seller created a bot through our button (or changed its token): fetch the token and connect it."""
        owner = (event.get("user") or {}).get("id")
        bot = event.get("bot") or {}
        if not owner or not bot.get("id"):
            return
        existing = self.registry.by_bot(bot["id"])
        if existing and existing["owner"] != owner:
            log.warning("Yönetilen bot %s başka bir sahibe geçti; mağaza eski sahibinde kaldı", bot["id"])
            return
        try:
            token = await self.hub_api("getManagedBotToken", user_id=bot["id"])
            tenant = await self.connect(owner, token)
        except (ShopError, TelegramError) as exc:
            reason = exc.description if isinstance(exc, TelegramError) else str(exc)
            await self.hub_api("sendMessage", chat_id=owner, text=f"❌ @{bot.get('username', '?')} bağlanamadı: {reason}",
                               reply_markup={"remove_keyboard": True})
            return
        if existing and existing["status"] != "deleted":
            return  # a token refresh: reconnected quietly
        warning = f"\n⚠️ Telegram ayarı tamamlanamadı: {tenant['last_sync_error']}" if tenant["last_sync_error"] else ""
        await self.hub_api("sendMessage", chat_id=owner, reply_markup={"remove_keyboard": True},
                           text=f"✅ @{tenant['username']} hazır ve mağazana bağlandı. Token kopyalamana gerek kalmadı.{warning}")
        await self._say(owner, "Paneli aç, 'Hızlı kurulum' ile 1 dakikada ilk ürününü satışa çıkar.")

    async def _offer_new_bot(self, owner: int) -> None:
        name = (self.settings.name or "Stars")[:20]
        await self.hub_api(
            "sendMessage", chat_id=owner,
            text="Aşağıdaki düğmeye bas, botuna bir ad ve kullanıcı adı seç. Bot oluşunca mağazan otomatik bağlanır; "
                 "@BotFather'a gidip token kopyalaman gerekmez.\n\n"
                 "Zaten bir botun varsa token'ını buraya yapıştır; mevcut işlevleri bozulmaz.",
            reply_markup={"keyboard": [[{"text": "🤖 Yeni mağaza botu oluştur",
                                         "request_managed_bot": {"request_id": 1, "suggested_name": f"{name} Mağaza"}}]],
                          "resize_keyboard": True, "one_time_keyboard": True})

    def buy_link(self) -> str:
        """Deep link that sells the license: the hub bot answers with a Stars invoice."""
        return f"https://t.me/{self.settings.bot_username}?start=lisans" if self.settings.bot_username else ""

    def panel_link(self) -> str:
        return f"https://t.me/{self.settings.bot_username}?start=panel" if self.settings.bot_username \
            else f"{self.settings.base_url}/panel"

    async def _license(self, owner: int) -> None:
        self.registry.ensure_owner(owner)
        until = self.pro_until(owner)
        if until:
            day = time.strftime("%d.%m.%Y", time.localtime(until))
            await self._say(owner, f"Lisansın aktif: {day} tarihine kadar. Her 30 günde {self.settings.pro_stars}⭐ ile "
                                   "otomatik uzar; Telegram ayarlarından iptal edebilirsin.")
            return
        if not self.settings.billing_enabled:
            await self._say(owner, "Lisans satışı şu an kapalı.")
            return
        invoice = await self.billing.create_invoice(owner, PRO_ID)
        await self.hub_api(
            "sendMessage", chat_id=owner,
            text=f"Mağaza Lisansı (Pro): {self.settings.pro_shops} mağaza, mağaza başına {self.settings.pro_products} "
                 f"ürün, markasız vitrin.\n⭐ {self.settings.pro_stars} / 30 gün, otomatik uzar.",
            reply_markup={"inline_keyboard": [
                [{"text": f"⭐ {self.settings.pro_stars} ile lisans al", "url": invoice["invoice_link"]}],
                [{"text": "🧰 Paneli aç", "web_app": {"url": f"{self.settings.base_url}/panel"}}],
            ]},
        )

    async def _hub_command(self, owner: int, command: str, argument: str = "") -> None:
        if command in ("/lisans", "/license", "/satinal") or (command == "/start" and argument == "lisans"):
            await self._license(owner)
            return
        if command in ("/yenimagaza", "/newshop") and self.settings.managed_bots:
            await self._offer_new_bot(owner)
        elif command in ("/yenimagaza", "/newshop"):
            await self._say(owner, "1) @BotFather → /newbot ile bir bot aç (ya da mevcut botunu kullan).\n"
                                   "2) Token'ı buraya yapıştır ya da panelde 'Mağaza bağla'ya gir.\n"
                                   "Stars doğrudan senin botunun bakiyesine yatar; Fragment'ten sen çekersin.")
        elif command in ("/magazalarim", "/myshops"):
            tenants = self.registry.tenants_of(owner)
            lines = [f"• @{t['username']}: {'satış açık' if t['sales_enabled'] else 'satış kapalı'}"
                     + ("" if t["status"] == "active" else f" ({t['status']})") for t in tenants]
            await self._say(owner, "\n".join(lines) if lines else "Henüz mağazan yok. /yenimagaza")
        elif command == "/plan":
            self.registry.ensure_owner(owner)
            plan = self.plan(owner)
            until = time.strftime("%d.%m.%Y", time.localtime(plan.until)) if plan.until else ""
            names = {"pro": "Pro", "trial": "Deneme (Pro özellikleri)", "free": "Ücretsiz"}
            await self._say(owner, f"Planın: {names[plan.name]}{' · ' + until + ' tarihine kadar' if until else ''}\n"
                                   f"{plan.max_shops} mağaza, mağaza başına {plan.max_products} ürün."
                                   + (f"\nLisans: {self.settings.pro_stars}⭐ / 30 gün. Satın al: /lisans" if plan.name != "pro" else ""))
        else:
            self.registry.ensure_owner(owner)
            await self._say(owner, f"{self.settings.name}: Telegram botun için hazır Stars mağazası.\n\n"
                                   "• Ürünlerini ekle, Stars ile tek dokunuşla sat; ödeme, teslimat, abonelik ve iade otomatik.\n"
                                   "• Para doğrudan senin botuna yatar, biz dokunmayız.\n"
                                   "• Mevcut bir botun varsa onu da bağlayabilirsin, diğer işlevleri bozulmaz.\n\n"
                                   "Başlamak için botunun token'ını buraya yapıştır ya da paneli aç."
                                   + ("\nHiç botun yoksa: /yenimagaza ile tek dokunuşta oluştur." if self.settings.managed_bots else ""))

    # ------------------------------------------------------------------ stats and background
    def stats(self, tenant) -> dict:
        db = self.store_for(tenant["id"]).db
        live = "NOT EXISTS (SELECT 1 FROM refunds r WHERE r.charge=p.charge)"
        total = db.execute(f"SELECT COUNT(*), COALESCE(SUM(stars),0) FROM payments p WHERE {live} AND stars>0").fetchone()
        month = db.execute(f"SELECT COUNT(*), COALESCE(SUM(stars),0) FROM payments p WHERE {live} AND stars>0 AND created>=?",
                           (time.time() - 30 * 86400,)).fetchone()
        refunds = db.execute("SELECT COUNT(*) FROM refunds WHERE charge NOT LIKE '%:%'").fetchone()[0]
        buyers = db.execute(f"SELECT COUNT(DISTINCT user) FROM payments p WHERE {live}").fetchone()[0]
        recent = db.execute(
            "SELECT p.charge, p.user, p.stars, p.created, p.expires, o.title, o.kind, o.answer, "
            "EXISTS (SELECT 1 FROM refunds r WHERE r.charge=p.charge) AS refunded "
            "FROM payments p JOIN orders o ON o.id=p.order_id ORDER BY p.created DESC LIMIT 30").fetchall()
        issues = self.store_for(tenant["id"]).open_issues()
        return {
            "payments": total[0], "stars": total[1], "payments_30d": month[0], "stars_30d": month[1],
            "refunds": refunds, "buyers": buyers,
            "recent": [dict(r) | {"refunded": bool(r["refunded"])} for r in recent],
            "issues": [dict(r) for r in issues],
        }

    async def redeliver_all(self) -> None:
        with contextlib.suppress(Exception):
            await self.billing.redeliver()
        for tenant in self.registry.all():
            try:
                await self.shop(tenant).tick()
            except Exception as exc:  # noqa: BLE001 - one tenant must not stop the others
                log.error("Kiracı %s yeniden teslim hatası: %s", tenant["id"], type(exc).__name__)

    def close(self) -> None:
        for store in self._stores.values():
            store.close()
        self.billing.store.close()
        self.registry.close()


# ---------------------------------------------------------------------- HTTP layer
from .main import OrderRequest, ReviewRequest, WaitRequest  # noqa: E402  same request bodies as the single shop


class ConnectRequest(BaseModel):
    token: str = Field(min_length=10, max_length=128)
    confirm_forward: bool = False
    forward_secret: str | None = Field(None, max_length=256)


class ShopPatch(BaseModel):
    shop_name: str | None = Field(None, max_length=64)
    support_text: str | None = Field(None, max_length=1024)
    terms_text: str | None = Field(None, max_length=2048)
    sales_enabled: bool | None = None
    referral_percent: int | None = Field(None, ge=0, le=90)
    cart_discount: int | None = Field(None, ge=0, le=90)
    sale_webhook: str | None = Field(None, max_length=512)
    forward_secret: str | None = Field(None, max_length=256)


class QuickStartRequest(BaseModel):
    template: str = Field(min_length=1, max_length=20)
    title: str | None = Field(None, max_length=64)
    stars: int | None = Field(None, ge=1, le=100000)
    content: str | None = Field(None, max_length=4096)
    contact: str | None = Field(None, max_length=200)
    channel_id: int | None = None


class HelperRequest(BaseModel):
    user: str = Field(min_length=2, max_length=40)  # @username of someone who started the shop bot, or a numeric id


class ShareRequest(BaseModel):
    channel: str | None = Field(None, max_length=64)


class HideRequest(BaseModel):
    hidden: bool


class BroadcastRequest(BaseModel):
    text: str = Field(min_length=1, max_length=3500)
    segment: str | None = Field(None, max_length=40)


class PromoRequest(BaseModel):
    code: str = Field(min_length=3, max_length=24)
    percent: int = Field(ge=1, le=90)
    days: int | None = Field(None, ge=1, le=365)
    max_uses: int | None = Field(None, ge=1, le=100000)
    product: str | None = Field(None, max_length=32)


class CustomerMessage(BaseModel):
    text: str = Field(min_length=1, max_length=4096)


class ImportRequest(BaseModel):
    table: str = Field(max_length=400_000)
    notify: bool = False
    dry_run: bool = True


class CustomerNote(BaseModel):
    note: str = Field(max_length=500)


class RefundRequest(BaseModel):
    charge: str = Field(min_length=1, max_length=256)


class AdminStatusRequest(BaseModel):
    status: str = Field(pattern="^(active|suspended)$")


def create_hub_app(settings: HubSettings | None = None, registry: Registry | None = None,
                   api_factory: ApiFactory | None = None, forwarder: Forwarder | None = None,
                   billing_store: Store | None = None, store_factory=None, background: bool = True) -> FastAPI:
    settings = settings or HubSettings.from_env()
    registry = registry or Registry(settings)
    client = httpx.AsyncClient(timeout=httpx.Timeout(40.0))
    api_factory = api_factory or (lambda token: BotAPI(token, client=client))

    async def http_forwarder(url: str, secret: str | None, update: dict) -> None:
        headers = {"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {}
        for attempt in range(2):
            try:
                from .outbound import TELEGRAM_WEBHOOK_PORTS, post_public_json
                response = await post_public_json(url, update, headers=headers, timeout=10.0,
                                                  ports=TELEGRAM_WEBHOOK_PORTS)
                if response.status_code < 500:
                    if response.status_code >= 400:
                        log.warning("Yönlendirilen güncelleme reddedildi (%s): gizli anahtarı kontrol et", response.status_code)
                    return
            except (httpx.HTTPError, ValueError, OSError, TimeoutError) as exc:
                log.warning("Yönlendirme başarısız (%s), deneme %s", type(exc).__name__, attempt + 1)
            await asyncio.sleep(0.5)

    hub = Hub(settings, registry, api_factory, forwarder or http_forwarder, billing_store, store_factory)

    async def loop():
        try:
            await hub.resync_outdated()
        except Exception as exc:  # noqa: BLE001 - a failed re-sync is retried at the next start
            log.warning("Mağazalar yeniden senkronlanamadı: %s", type(exc).__name__)
        while True:
            await hub.redeliver_all()
            await asyncio.sleep(60)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(loop()) if background else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.aclose()

    app = FastAPI(title=settings.name, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.hub = hub

    @app.exception_handler(ShopError)
    async def shop_error(_request: Request, exc: ShopError):
        body = {"detail": str(exc)}
        if isinstance(exc, NeedsConfirmation):
            body |= {"needs_confirm": True, "webhook_url": exc.webhook_url}
        return JSONResponse(body, status_code=exc.status)

    @app.exception_handler(ConfigError)
    async def config_error(_request: Request, exc: ConfigError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/health")
    async def health():
        return {"ok": True}

    # ----------------------------------------------------------- buyer Mini App per tenant
    def tenant_by_slug(slug: str):
        tenant = registry.by_slug(slug)
        if not tenant:
            raise HTTPException(404, "Mağaza bulunamadı.")
        return tenant

    def buyer(tenant, init_data: str | None) -> int:
        try:
            user = initdata.validate(init_data or "", registry.token(tenant), settings.init_data_max_age)
        except initdata.InvalidInitData:
            raise HTTPException(401, "Telegram oturumu doğrulanamadı. Mağazayı bot üzerinden yeniden aç.") from None
        hub.store_for(tenant["id"]).touch_contact(user)
        return user["id"]

    @app.get("/s/{slug}")
    @app.get("/s/{slug}/")
    @app.get("/s/{slug}/app")
    async def shop_index(slug: str):
        tenant_by_slug(slug)
        return assets.page(WEBAPP_DIR / "index.html")

    @app.get("/s/{slug}/api/config")
    async def shop_config(slug: str, x_telegram_init_data: str | None = Header(None)):
        tenant = tenant_by_slug(slug)
        shop_settings = registry.shop_settings(tenant)
        body = {"shop_name": shop_settings.shop_name, "sales_enabled": shop_settings.sales_enabled,
                "support": shop_settings.support_text, "terms": shop_settings.terms_text,
                "bot_username": tenant["username"], "referral_percent": shop_settings.referral_percent}
        if hub.plan(tenant["owner"]).branding:
            link = f"https://t.me/{settings.bot_username}" if settings.bot_username else settings.base_url
            body["powered_by"] = {"text": f"{settings.name} ile yapıldı", "url": link}
            if hub.buy_link():
                body["buy"] = {"text": f"Sen de Stars mağazası aç · ⭐{settings.pro_stars}/30 gün", "url": hub.buy_link()}
        try:
            viewer = initdata.validate(x_telegram_init_data or "", shop_settings.bot_token,
                                       settings.init_data_max_age)["id"]
        except initdata.InvalidInitData:
            viewer = None
        if viewer == tenant["owner"]:
            body["admin_url"] = hub.panel_link()  # only the shop owner sees the way to the panel
            if hub.buy_link():
                body["license_url"] = hub.buy_link()
        return body

    @app.get("/s/{slug}/api/products")
    async def shop_products(slug: str):
        return hub.shop(tenant_by_slug(slug)).catalog()

    @app.get("/s/{slug}/api/quote")
    async def shop_quote(slug: str, product_id: str, code: str | None = None):
        return hub.shop(tenant_by_slug(slug)).quote(product_id, code)

    @app.post("/s/{slug}/api/orders")
    async def shop_order(slug: str, body: OrderRequest, x_telegram_init_data: str | None = Header(None)):
        tenant = tenant_by_slug(slug)
        user = buyer(tenant, x_telegram_init_data)
        try:
            return await hub.shop(tenant).create_invoice(user, body.product_id, body.code, body.gift,
                                                        body.answer, body.amount)
        except TelegramError as exc:
            log.error("Kiracı %s fatura oluşturamadı: %s", tenant["id"], exc.description)
            raise HTTPException(502, "Fatura oluşturulamadı, biraz sonra tekrar dene.") from None

    @app.get("/s/{slug}/api/orders/{order_id}")
    async def shop_order_status(slug: str, order_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = tenant_by_slug(slug)
        return hub.shop(tenant).order_status(buyer(tenant, x_telegram_init_data), order_id)

    @app.get("/s/{slug}/api/purchases")
    async def shop_purchases(slug: str, x_telegram_init_data: str | None = Header(None)):
        tenant = tenant_by_slug(slug)
        return hub.shop(tenant).purchases(buyer(tenant, x_telegram_init_data))

    @app.get("/s/{slug}/api/photo/{product_id}")
    async def shop_photo(slug: str, product_id: str):
        try:
            data = await hub.shop(tenant_by_slug(slug)).photo_bytes(product_id)
        except TelegramError:
            raise HTTPException(502, "Görsel alınamadı.") from None
        if not data:
            raise HTTPException(404)
        return Response(data, media_type=assets.image_type(data), headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/s/{slug}/api/reviews")
    async def shop_reviews(slug: str, product_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = tenant_by_slug(slug)
        viewer = None
        if x_telegram_init_data:
            with contextlib.suppress(HTTPException, ShopError):
                viewer = buyer(tenant, x_telegram_init_data)
        return hub.shop(tenant).reviews(product_id, viewer)

    @app.post("/s/{slug}/api/reviews")
    async def shop_add_review(slug: str, body: ReviewRequest, x_telegram_init_data: str | None = Header(None)):
        tenant = tenant_by_slug(slug)
        return await hub.shop(tenant).add_review(buyer(tenant, x_telegram_init_data), body.product_id, body.rating, body.text)

    @app.post("/s/{slug}/api/waitlist")
    async def shop_waitlist(slug: str, body: WaitRequest, x_telegram_init_data: str | None = Header(None)):
        tenant = tenant_by_slug(slug)
        return hub.shop(tenant).join_waitlist(buyer(tenant, x_telegram_init_data), body.product_id)

    # ----------------------------------------------------------- webhooks
    @app.post("/t/{tenant_id}/webhook")
    async def tenant_webhook(tenant_id: str, request: Request,
                             x_telegram_bot_api_secret_token: str | None = Header(None)):
        tenant = registry.tenant(tenant_id)
        # Deleted tenants still get their late payments recorded, as long as the secret matches.
        if not tenant or not hmac.compare_digest(x_telegram_bot_api_secret_token or "", tenant["webhook_secret"]):
            raise HTTPException(403)
        update = await request.json()
        try:
            await hub.tenant_update(tenant, update)
        except Exception:
            raise HTTPException(500) from None
        return {"ok": True}

    @app.post("/hub/webhook")
    async def hub_webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(None)):
        if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", settings.webhook_secret):
            raise HTTPException(403)
        update = await request.json()
        try:
            await hub.hub_update(update)
        except Exception:
            raise HTTPException(500) from None
        return {"ok": True}

    # ----------------------------------------------------------- seller panel
    def owner_id(init_data: str | None) -> int:
        try:
            owner = initdata.validate(init_data or "", settings.bot_token, settings.init_data_max_age)["id"]
        except initdata.InvalidInitData:
            raise HTTPException(401, "Telegram oturumu doğrulanamadı. Paneli bot üzerinden yeniden aç.") from None
        registry.ensure_owner(owner)
        return owner

    async def check_channel(tenant, item) -> None:
        """Selling channel access needs the shop bot as an admin that can invite and remove members."""
        if not isinstance(item, dict):
            raise ShopError("Geçersiz ürün")
        product = validate_product(item)  # same validation as saving, so the channel id is an int here
        if product.channel_id is None:
            return
        try:
            member = await hub.api_for(tenant)("getChatMember", chat_id=product.channel_id, user_id=tenant["bot_id"])
        except TelegramError:
            raise ShopError("Kanal bulunamadı ya da bot kanalda değil. Botu kanala yönetici olarak ekle.") from None
        if member.get("status") != "administrator" or not member.get("can_invite_users"):
            raise ShopError("Bot bu kanalda yönetici değil ya da 'Kullanıcı davet et' yetkisi kapalı.")
        if not member.get("can_restrict_members"):
            raise ShopError("Botun 'Üyeleri yasakla' yetkisi kapalı: süresi biten aboneler kanaldan çıkarılamaz.")

    def admin_id(init_data: str | None) -> int:
        owner = owner_id(init_data)
        if owner not in settings.admin_ids:
            # Ordinary sellers should not be able to enumerate the operator surface.
            raise HTTPException(404, "Bulunamadı.")
        return owner

    def tenant_view(tenant) -> dict:
        products = [dict(p) for p in registry.products(tenant["id"])]
        channels = [{"id": c["id"], "title": c["title"], "type": c["type"],
                     "ready": bool(c["can_invite"]) and bool(c["can_restrict"])}
                    for c in hub.store_for(tenant["id"]).channels()]
        limit = hub.plan(tenant["owner"]).max_products
        store = hub.store_for(tenant["id"])
        files = store.product_files()
        waiting, ratings, photos = store.waitlist_counts(), store.ratings(), store.product_photos()
        for index, product in enumerate(products):
            product["group"] = product.pop("grp", None)
            product["lessons"] = json.loads(product["lessons"]) if product.get("lessons") else []
            product["photo_uploaded"] = product["id"] in photos
            product["waiting"] = waiting.get(product["id"], 0)
            product["rating"], product["reviews"] = ratings.get(product["id"], (None, 0))
            product["over_limit"] = index >= limit
            product["file"] = files.get(product["id"], {}).get("name") or files.get(product["id"], {}).get("kind")
            product.pop("tenant", None)
        return public_tenant(tenant, settings) | {"products": products, "channels": channels,
                                                  "helpers": registry.helpers(tenant["id"])}

    @app.get("/panel")
    @app.get("/panel/")
    async def panel_index():
        return assets.page(PANEL_DIR / "index.html")

    @app.get("/panel/api/me")
    async def panel_me(x_telegram_init_data: str | None = Header(None)):
        owner = owner_id(x_telegram_init_data)
        plan = hub.plan(owner)
        return {"owner": owner, "plan": plan.public(), "pro_stars": settings.pro_stars,
                "billing_enabled": settings.billing_enabled, "hub_name": settings.name,
                "is_admin": owner in settings.admin_ids,
                "shops": [public_tenant(t, settings) for t in registry.tenants_of(owner)]}

    @app.get("/panel/api/admin/overview")
    async def panel_admin_overview(x_telegram_init_data: str | None = Header(None)):
        admin_id(x_telegram_init_data)
        shops = []
        totals = {"shops": 0, "active": 0, "suspended": 0, "payments": 0,
                  "stars": 0, "issues": 0, "owners": set()}
        for tenant in registry.all():
            stats = hub.stats(tenant)
            plan = hub.plan(tenant["owner"])
            shops.append(public_tenant(tenant, settings) | {
                "owner": tenant["owner"], "plan": plan.public(),
                "payments": stats["payments"], "stars": stats["stars"],
                "issues": len(stats["issues"]),
            })
            totals["shops"] += 1
            totals[tenant["status"]] += 1
            totals["payments"] += stats["payments"]
            totals["stars"] += stats["stars"]
            totals["issues"] += len(stats["issues"])
            totals["owners"].add(tenant["owner"])
        totals["owners"] = len(totals["owners"])
        return {"totals": totals, "shops": shops}

    @app.post("/panel/api/admin/shops/{tenant_id}/status")
    async def panel_admin_status(tenant_id: str, body: AdminStatusRequest,
                                 x_telegram_init_data: str | None = Header(None)):
        admin_id(x_telegram_init_data)
        tenant = registry.tenant(tenant_id)
        if not tenant or tenant["status"] == "deleted":
            raise HTTPException(404, "Mağaza bulunamadı.")
        fields = {"status": body.status}
        if body.status == "suspended":
            fields["sales_enabled"] = False
        return public_tenant(registry.update(tenant_id, **fields), settings)

    @app.post("/panel/api/shops")
    async def panel_connect(body: ConnectRequest, x_telegram_init_data: str | None = Header(None)):
        owner = owner_id(x_telegram_init_data)
        tenant = await hub.connect(owner, body.token, body.confirm_forward, body.forward_secret)
        return tenant_view(tenant)

    @app.get("/panel/api/templates")
    async def panel_templates(x_telegram_init_data: str | None = Header(None)):
        owner_id(x_telegram_init_data)
        return quickstart.public_templates()

    @app.post("/panel/api/shops/{tenant_id}/quickstart")
    async def panel_quickstart(tenant_id: str, body: QuickStartRequest, x_telegram_init_data: str | None = Header(None)):
        """First product, /paysupport and /terms texts, sales on: a working shop in one step."""
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        if tenant["status"] != "active":
            raise ShopError("Mağaza askıya alınmış; satış açılamaz. Destekle iletişime geç.", 403)
        texts = {}
        if (body.contact or "").strip() or not tenant["support_text"].strip():
            texts["support_text"] = quickstart.support_text(body.contact or "")
        if not tenant["terms_text"].strip():
            texts["terms_text"] = quickstart.TEMPLATES[body.template].terms if body.template in quickstart.TEMPLATES else ""
        taken = {r["id"] for r in registry.products(tenant_id, include_archived=True)}
        item = quickstart.build_product(body.template, body.title, body.stars, body.content, body.channel_id, taken)
        await check_channel(tenant, item)
        registry.save_product(tenant_id, item, hub.plan(tenant["owner"]).max_products, create=True)
        tenant = registry.update(tenant_id, **texts, sales_enabled=True)
        return tenant_view(tenant) | {
            "first_product": item["id"],
            "product_link": f"https://t.me/{tenant['username']}?start=p_{item['id']}",
        }

    @app.get("/panel/api/shops/{tenant_id}")
    async def panel_shop(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return tenant_view(tenant) | {"stats": hub.stats(tenant)}

    @app.patch("/panel/api/shops/{tenant_id}")
    async def panel_update(tenant_id: str, body: ShopPatch, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        fields = body.model_dump(exclude_none=True)
        if "forward_secret" in fields and not tenant["forward_url"]:
            raise ShopError("Yönlendirme yalnızca mevcut sunucusu olan botlarda kullanılır.")
        merged = {k: fields.get(k, tenant[k]) for k in ("support_text", "terms_text")}
        if fields.get("sales_enabled") and (not merged["support_text"].strip() or not merged["terms_text"].strip()):
            raise ShopError("Satışı açmadan önce destek ve koşul metnini yaz (Telegram /paysupport ve /terms ister).")
        if fields.get("sales_enabled") and tenant["status"] != "active":
            raise ShopError("Mağaza askıya alınmış; satış açılamaz. Destekle iletişime geç.", 403)
        if fields.get("sales_enabled") and not registry.product_count(tenant_id):
            raise ShopError("Satışı açmadan önce en az bir ürün ekle.")
        return tenant_view(registry.update(tenant_id, **fields))

    @app.post("/panel/api/shops/{tenant_id}/sync")
    async def panel_sync(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        await hub.sync(tenant)
        return tenant_view(registry.tenant(tenant_id))

    @app.delete("/panel/api/shops/{tenant_id}")
    async def panel_delete(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        await hub.remove(tenant)
        return {"ok": True}

    @app.post("/panel/api/shops/{tenant_id}/products")
    async def panel_add_product(tenant_id: str, request: Request, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        item = await request.json()
        await check_channel(tenant, item)
        registry.save_product(tenant_id, item, hub.plan(tenant["owner"]).max_products, create=True)
        return tenant_view(tenant)

    @app.put("/panel/api/shops/{tenant_id}/products/{product_id}")
    async def panel_edit_product(tenant_id: str, product_id: str, request: Request,
                                 x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        item = await request.json()
        if not isinstance(item, dict):
            raise ShopError("Geçersiz ürün")
        item["id"] = product_id
        await check_channel(tenant, item)
        registry.save_product(tenant_id, item, hub.plan(tenant["owner"]).max_products, create=False)
        return tenant_view(tenant)

    @app.get("/panel/api/shops/{tenant_id}/customers")
    async def panel_customers(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        store = hub.store_for(tenant["id"])
        return {"funnel": store.funnel(), "customers": store.customers(limit=300)}

    @app.post("/panel/api/shops/{tenant_id}/customers/{user}/message")
    async def panel_message_customer(tenant_id: str, user: int, body: CustomerMessage,
                                     x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        store = hub.store_for(tenant["id"])
        if not store.db.execute("SELECT 1 FROM contacts WHERE user=?", (user,)).fetchone():
            raise ShopError("Bu kişi mağazanla hiç konuşmamış.", 404)
        try:
            await hub.shop(tenant).send_to_customer(user, body.text)
        except TelegramError as exc:
            raise ShopError(f"Gönderilemedi: {exc.description}") from None
        return {"ok": True}

    @app.post("/panel/api/shops/{tenant_id}/import")
    async def panel_import(tenant_id: str, body: ImportRequest, x_telegram_init_data: str | None = Header(None)):
        """Move customers who paid in the old payment system: dry_run checks, then the real run adds them."""
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        result = await hub.shop(tenant).import_access(body.table, notify=body.notify, dry_run=body.dry_run)
        return result | {"stats": hub.store_for(tenant["id"]).import_stats()}

    @app.get("/panel/api/shops/{tenant_id}/import")
    async def panel_import_stats(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return hub.store_for(tenant["id"]).import_stats()

    @app.put("/panel/api/shops/{tenant_id}/customers/{user}/note")
    async def panel_customer_note(tenant_id: str, user: int, body: CustomerNote,
                                  x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        if not hub.store_for(tenant["id"]).set_note(user, body.note.strip()):
            raise ShopError("Müşteri bulunamadı.", 404)
        return {"ok": True}

    @app.get("/panel/api/shops/{tenant_id}/helpers")
    async def panel_helpers(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return registry.helpers(tenant["id"])

    @app.post("/panel/api/shops/{tenant_id}/helpers")
    async def panel_add_helper(tenant_id: str, body: HelperRequest, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        store = hub.store_for(tenant["id"])
        wanted = body.user.strip().lstrip("@")
        contact = None
        if wanted.isdigit():
            contact = store.contact(int(wanted))
        else:
            contact = store.db.execute("SELECT * FROM contacts WHERE lower(username)=?", (wanted.lower(),)).fetchone()
        if not contact:
            raise ShopError(f"Önce yardımcın @{tenant['username']} botunu açıp /start yazmalı; sonra tekrar ekle.")
        if contact["user"] == tenant["owner"]:
            raise ShopError("Mağaza sahibi zaten yönetici.")
        try:
            registry.add_helper(tenant["id"], contact["user"], contact["name"] or contact["username"])
        except ConfigError as exc:
            raise ShopError(str(exc)) from None
        with contextlib.suppress(Exception):
            await hub.shop(registry.tenant(tenant["id"])).api(
                "sendMessage", chat_id=contact["user"],
                text=f"👋 {tenant['shop_name']} mağazasına yardımcı yönetici olarak eklendin. Satış bildirimleri sana da "
                     "gelecek; komutlar için /admin yaz.")
        return registry.helpers(tenant["id"])

    @app.delete("/panel/api/shops/{tenant_id}/helpers/{user}")
    async def panel_remove_helper(tenant_id: str, user: int, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        if not registry.remove_helper(tenant["id"], user):
            raise ShopError("Bu yardımcı bulunamadı.", 404)
        return registry.helpers(tenant["id"])

    @app.post("/panel/api/shops/{tenant_id}/products/{product_id}/share")
    async def panel_share(tenant_id: str, product_id: str, body: ShareRequest,
                          x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        target = body.channel or tenant["owner"]
        try:
            await hub.shop(tenant).share_card(product_id, target)
        except TelegramError as exc:
            if body.channel:
                raise ShopError(f"Kanala gönderilemedi: bot orada yönetici ve mesaj gönderebilir olmalı. ({exc.description})")
            raise ShopError(f"Gönderilemedi; önce @{tenant['username']} botunu açıp /start yaz. ({exc.description})")
        return {"sent": True, "to": "channel" if body.channel else "owner"}

    @app.get("/panel/api/shops/{tenant_id}/sales")
    async def panel_sales(tenant_id: str, days: int = 30, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return hub.store_for(tenant["id"]).daily_sales(max(7, min(days, 90)))

    @app.get("/panel/api/shops/{tenant_id}/sources")
    async def panel_sources(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return hub.store_for(tenant["id"]).source_stats()

    @app.get("/panel/api/shops/{tenant_id}/reviews")
    async def panel_reviews(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return hub.store_for(tenant["id"]).reviews(limit=100, include_hidden=True)

    @app.put("/panel/api/shops/{tenant_id}/reviews/{product_id}/{user}")
    async def panel_hide_review(tenant_id: str, product_id: str, user: int, body: HideRequest,
                                x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        if not hub.store_for(tenant["id"]).hide_review(product_id, user, body.hidden):
            raise ShopError("Yorum bulunamadı.", 404)
        return {"hidden": body.hidden}

    @app.post("/panel/api/shops/{tenant_id}/report")
    async def panel_report(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        """The shop's own bot sends the CSV files to the owner (the owner has opened that bot before)."""
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        try:
            await hub.shop(tenant).send_reports(tenant["owner"])
        except TelegramError as exc:
            raise ShopError(f"Rapor gönderilemedi; önce @{tenant['username']} botunu açıp /start yaz. ({exc.description})")
        return {"sent": True}

    @app.get("/panel/api/shops/{tenant_id}/broadcast")
    async def panel_broadcast_state(tenant_id: str, segment: str | None = None,
                                    x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return hub.shop(tenant).broadcast_state(segment=segment)

    @app.post("/panel/api/shops/{tenant_id}/broadcast")
    async def panel_broadcast(tenant_id: str, body: BroadcastRequest, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        shop = hub.shop(tenant)
        queued = shop.start_broadcast(body.text, segment=body.segment)
        return {"queued": queued} | shop.broadcast_state(segment=body.segment)

    @app.get("/panel/api/shops/{tenant_id}/promos")
    async def panel_promos(tenant_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        return {"promos": hub.store_for(tenant["id"]).promos(), "bot": tenant["username"]}

    @app.post("/panel/api/shops/{tenant_id}/promos")
    async def panel_add_promo(tenant_id: str, body: PromoRequest, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        args = [body.code, str(body.percent)]
        if body.days:
            args.append(f"{body.days}g")
        if body.max_uses:
            args.append(f"{body.max_uses}x")
        if body.product:
            args.append(body.product)
        reply = hub.shop(tenant)._promo_command(" ".join(args))
        if not reply.startswith("✅"):
            raise ShopError(reply)
        return {"promos": hub.store_for(tenant["id"]).promos(), "bot": tenant["username"]}

    @app.delete("/panel/api/shops/{tenant_id}/promos/{code}")
    async def panel_delete_promo(tenant_id: str, code: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        hub.store_for(tenant["id"]).deactivate_promo(code)
        return {"promos": hub.store_for(tenant["id"]).promos(), "bot": tenant["username"]}

    @app.delete("/panel/api/shops/{tenant_id}/products/{product_id}")
    async def panel_archive_product(tenant_id: str, product_id: str, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        if not registry.archive_product(tenant_id, product_id):
            raise ShopError("Ürün bulunamadı.", 404)
        return tenant_view(tenant)

    @app.post("/panel/api/shops/{tenant_id}/refund")
    async def panel_refund(tenant_id: str, body: RefundRequest, x_telegram_init_data: str | None = Header(None)):
        tenant = hub.owned_tenant(owner_id(x_telegram_init_data), tenant_id)
        try:
            refunded = await hub.shop(tenant).refund(body.charge)
        except TelegramError as exc:
            raise ShopError(f"Telegram iadeyi reddetti: {exc.description}", 502) from None
        return {"refunded": refunded}

    @app.post("/panel/api/plan/invoice")
    async def panel_plan_invoice(x_telegram_init_data: str | None = Header(None)):
        owner = owner_id(x_telegram_init_data)
        try:
            return await hub.billing.create_invoice(owner, PRO_ID)
        except TelegramError as exc:
            log.error("Plan faturası oluşturulamadı: %s", exc.description)
            raise HTTPException(502, "Fatura oluşturulamadı, biraz sonra tekrar dene.") from None

    @app.get("/panel/api/plan/orders/{order_id}")
    async def panel_plan_order(order_id: str, x_telegram_init_data: str | None = Header(None)):
        return hub.billing.order_status(owner_id(x_telegram_init_data), order_id)

    app.mount("/panel/static", StaticFiles(directory=PANEL_DIR), name="panel")
    app.mount("/static", StaticFiles(directory=WEBAPP_DIR), name="static")
    return app


def app() -> FastAPI:  # factory for `uvicorn app.hub:app --factory`
    logging.basicConfig(level=logging.INFO)
    return create_hub_app()
