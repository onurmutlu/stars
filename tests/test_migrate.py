"""Moving customers who paid with a card provider to Stars without taking their paid time away."""
import asyncio
import time

import pytest

from app import migrate
from tests.conftest import ADMIN, BUYER, OTHER, headers, hook, paid
from tests.test_hub import SELLER, SELLER2, hub_client, panel, ready_shop, world  # noqa: F401  fixtures
from tests.test_shop import channel_client, order

NOW = 1_800_000_000.0  # a fixed moment for the parser


# ------------------------------------------------------------------ the table
def test_parser_reads_dates_days_and_separators():
    table = "﻿User_ID;Product;Until\n123456789;vip;2027-01-15\n@222;vip;15.01.2027\n333;pdf;\n"
    grants, errors = migrate.parse(table, now=1_780_000_000)
    assert errors == []
    assert [(g.user, g.product) for g in grants] == [(123456789, "vip"), (222, "vip"), (333, "pdf")]
    assert grants[0].until == grants[1].until  # the same day, end of day, in both formats
    assert time.localtime(grants[0].until).tm_hour == 23 and grants[2].until is None
    grants, errors = migrate.parse("telegram_id,urun,gun\n5,vip,10\n", now=NOW)
    assert grants[0].until == NOW + 10 * 86400 and not errors
    grants, _ = migrate.parse("id\tproduct\texpires\n7\tvip\t1800090000\n", now=NOW)
    assert grants[0].until == 1800090000.0


def test_parser_reports_bad_lines_and_keeps_good_ones():
    table = ("user_id;product;until\na b;vip;2027-01-01\n5;;2027-01-01\n6;vip;2020-01-01\n"
             "7;vip;31-31-2027\n8;vip;2027-03-01\n8;vip;2027-04-01\n9;vip;\n")
    grants, errors = migrate.parse(table, now=1_780_000_000)
    assert [g.user for g in grants] == [8, 9]
    assert len(errors) == 5
    assert "anlaşılamadı" in errors[0] and "ürün boş" in errors[1] and "geçmiş" in errors[2]
    assert "anlaşılamadı" in errors[3] and "iki kez" in errors[4]
    with pytest.raises(migrate.MigrationError):
        migrate.parse("123;vip;2027-01-01\n", now=NOW)  # no header
    with pytest.raises(migrate.MigrationError):
        migrate.parse("   ", now=NOW)


# ------------------------------------------------------------------ importing into a shop
def run(coro):
    return asyncio.run(coro)


def test_import_keeps_access_without_sales_and_is_idempotent(api, store):
    with channel_client(api, store) as client:
        shop = client.app.state.shop
        table = (f"user_id;product;days\n{BUYER};vip;10\n{OTHER};arsiv;\n"
                 f"{ADMIN};nope;5\n4444;vip;\n")
        check = run(shop.import_access(table, dry_run=True))
        assert check["ready"] == 2 and check["added"] == 0 and len(check["errors"]) == 2
        assert "ürün yok" in check["errors"][0] and "bitiş tarihi" in check["errors"][1]
        assert not store.paid_orders(BUYER)  # a dry run changes nothing

        result = run(shop.import_access(table))
        assert result["added"] == 2 and not api.of("sendMessage")  # no message unless asked
        (view,) = client.get("/api/purchases", headers=headers()).json()
        assert view["status"] == "paid" and abs(view["access_until"] - (time.time() + 10 * 86400)) < 86400
        assert client.get("/api/purchases", headers=headers(OTHER)).json()[0]["status"] == "paid"
        assert store.has_access(store.paid_orders(OTHER)[0], time.time() + 3650 * 86400)  # lifetime
        # already a member: no invite link is made, and nothing counts as a sale
        assert not api.of("createChatInviteLink")
        assert store.sold_count("vip") == 0 and store.summary(0, time.time() + 1)["sales"] == 0
        assert store.contact(BUYER)["source"] == "gecis"
        # running the same table again adds nobody
        again = run(shop.import_access(table))
        assert again["added"] == 0 and len(again["skipped"]) == 2
        # still inside the paid period: cannot be bought again yet
        assert client.post("/api/orders", json={"product_id": "vip"}, headers=headers()).status_code == 409


def test_moved_customer_is_told_reminded_and_removed_if_not_renewed(api, store):
    with channel_client(api, store) as client:
        shop = client.app.state.shop
        api.fail["sendMessage"] = 1  # the first person never opened the bot
        result = run(shop.import_access(f"user_id;product;days\n{OTHER};vip;20\n{BUYER};vip;2\n", notify=True))
        assert result["notified"] == 1 and result["unreached"] == 1
        notice = api.of("sendMessage")[-1]
        assert notice["chat_id"] == BUYER and "Telegram Stars" in notice["text"] and "devam ediyor" in notice["text"]
        # three days before the end: continue in Stars, monthly
        assert run(shop.warn_expiring(time.time())) == 1
        warning = api.of("sendMessage")[-1]
        assert "önceki ödeme sisteminde" in warning["text"]
        button = warning["reply_markup"]["inline_keyboard"][0][0]
        assert button["text"] == "⭐ Stars ile devam et · ⭐100/ay" and button["web_app"]["url"].endswith("?p=vip")
        # not renewed: removed from the channel when the paid period ends
        later = time.time() + 3 * 86400
        run(shop.sweep_channels(later))
        assert api.of("banChatMember")[0] == {"chat_id": -1005, "user_id": BUYER, "until_date": int(later) + 60}
        assert len(api.of("banChatMember")) == 1  # the other one still has 20 days


def test_renewing_in_stars_keeps_the_member_in_the_channel(api, store):
    with channel_client(api, store) as client:
        shop = client.app.state.shop
        run(shop.import_access(f"user_id;product;days\n{BUYER};vip;2\n"))
        order_id = order(client, "vip")  # allowed in the last three days
        hook(client, paid(order_id, amount=100, charge="s1", subscription_expiration_date=int(time.time()) + 30 * 86400))
        assert store.import_stats() == {"imported": 1, "active": 1, "converted": 1}
        assert run(shop.warn_expiring(time.time())) == 0  # already continued
        run(shop.sweep_channels(time.time() + 3 * 86400))
        assert not api.of("banChatMember")


def test_taking_back_a_moved_grant_needs_no_stars_refund(api, store):
    with channel_client(api, store) as client:
        shop = client.app.state.shop
        run(shop.import_access(f"user_id;product;days\n{BUYER};vip;9\n"))
        (payment,) = store.live_payments(store.paid_orders(BUYER)[0]["id"])
        assert payment["charge"].startswith("import:") and payment["stars"] == 0
        assert run(shop.refund(payment["charge"])) is True
        assert not api.of("refundStarPayment")
        run(shop.sweep_channels())
        assert api.of("banChatMember")[0]["user_id"] == BUYER


def test_expired_notice_for_a_moved_one_time_pass(api, store):
    from fastapi.testclient import TestClient
    from app.config import Product
    from app.main import create_app
    from tests.conftest import make_settings
    products = {"kamp": Product("kamp", "Kamp", "k", 90, "link", access_days=30)}
    with TestClient(create_app(make_settings(), products, store, api, background=False)) as client:
        shop = client.app.state.shop
        run(shop.import_access(f"user_id;product;days\n{BUYER};kamp;5\n"))
        assert run(shop.notify_expired(time.time() + 6 * 86400)) == 1
        assert "önceki ödeme dönemin bitti" in api.of("sendMessage")[-1]["text"]


# ------------------------------------------------------------------ seller panel
def test_panel_import_checks_then_imports_and_is_private(hub_client):
    shop = ready_shop(hub_client, products=({"id": "club", "stars": 100, "kind": "subscription"},))
    url = f"/panel/api/shops/{shop['id']}/import"
    table = f"user_id;product;days\n{BUYER};club;15\n77;yok;3\n"
    check = hub_client.post(url, json={"table": table}, headers=panel()).json()
    assert check["dry_run"] and check["ready"] == 1 and check["added"] == 0 and len(check["errors"]) == 1
    done = hub_client.post(url, json={"table": table, "dry_run": False}, headers=panel()).json()
    assert done["added"] == 1 and done["stats"] == {"imported": 1, "active": 1, "converted": 0}
    assert hub_client.get(url, headers=panel()).json()["imported"] == 1
    assert hub_client.post(url, json={"table": table}, headers=panel(SELLER2)).status_code == 404
    bad = hub_client.post(url, json={"table": "sadece;metin"}, headers=panel())
    assert bad.status_code == 400 and "başlık" in bad.json()["detail"]


def test_username_is_resolved_from_people_who_talked_to_the_bot(api, store):
    with channel_client(api, store) as client:
        shop = client.app.state.shop
        store.touch_contact({"id": BUYER, "username": "Ayse_K"})
        result = run(shop.import_access("user_id;product;days\n@ayse_k;vip;10\n@yabanci;vip;10\n"))
        assert result["added"] == 1 and store.paid_orders(BUYER)[0]["imported"] == 1
        assert "hiç konuşmamış" in result["errors"][0]


# ------------------------------------------------------------------ Bot API 10.2: subscription state changes
def sub_event(order_id, state, user=BUYER):
    return {"update_id": 900, "subscription": {"user": {"id": user, "first_name": "Ayşe"},
                                               "invoice_payload": order_id, "state": state}}


def test_subscription_cancel_fail_and_resume_are_reported_once(api, store):
    with channel_client(api, store) as client:
        order_id = order(client, "vip")
        hook(client, paid(order_id, amount=100, charge="s1", subscription_expiration_date=int(time.time()) + 30 * 86400))
        before = len(api.of("sendMessage"))
        assert hook(client, sub_event(order_id, "canceled")).status_code == 200
        user_msg, admin_msg = api.of("sendMessage")[before:]
        assert user_msg["chat_id"] == BUYER and "yenilenmeyecek" in user_msg["text"] and "tarihine kadar" in user_msg["text"]
        assert admin_msg["chat_id"] == ADMIN and "iptal" in admin_msg["text"]
        hook(client, sub_event(order_id, "canceled"))  # Telegram may repeat itself
        assert len(api.of("sendMessage")) == before + 2
        hook(client, sub_event(order_id, "active"))
        assert "yeniden aktif" in api.of("sendMessage")[-2]["text"]
        hook(client, sub_event(order_id, "failed"))
        assert "ödemesi alınamadı" in api.of("sendMessage")[-2]["text"]
        report = store.summary(time.time() - 60, time.time() + 1)
        assert (report["canceled"], report["failed"], report["resumed"]) == (0, 1, 0)  # latest state per order
        # cancelling changes nothing about access: it ends with the paid period
        assert client.get("/api/purchases", headers=headers()).json()[0]["status"] == "paid"


def test_subscription_update_for_someone_else_or_unknown_order_is_ignored(api, store):
    with channel_client(api, store) as client:
        order_id = order(client, "vip")
        hook(client, paid(order_id, amount=100, charge="s1", subscription_expiration_date=int(time.time()) + 30 * 86400))
        before = len(api.of("sendMessage"))
        hook(client, sub_event(order_id, "canceled", user=OTHER))
        hook(client, sub_event("yok", "canceled"))
        hook(client, sub_event(order_id, "paused"))
        hook(client, sub_event(order_id, "active"))  # first report "active": nothing changed
        assert len(api.of("sendMessage")) == before


def test_hub_asks_telegram_for_subscription_updates():
    from app.hub import FORWARD_SHOP_UPDATES, SHOP_UPDATES
    assert "subscription" in SHOP_UPDATES and "subscription" in FORWARD_SHOP_UPDATES


def test_hub_repoints_shops_set_by_an_older_version_once(hub_client):
    import asyncio as _asyncio

    from app.hub import SYNC_VERSION
    shop = ready_shop(hub_client)
    hub = hub_client.app.state.hub
    registry = hub.registry
    assert registry.tenant(shop["id"])["sync_version"] == SYNC_VERSION  # connecting syncs with the current version
    with registry.db:
        registry.db.execute("UPDATE tenants SET sync_version=1 WHERE id=?", (shop["id"],))
    assert _asyncio.run(hub.resync_outdated()) == 1
    assert registry.tenant(shop["id"])["sync_version"] == SYNC_VERSION
    assert _asyncio.run(hub.resync_outdated()) == 0


# ------------------------------------------------------------------ Bot API 9.6: one-tap shop bots for sellers
def managed_update(bot_id, owner=SELLER2, update_id=950):
    return {"update_id": update_id, "managed_bot": {"user": {"id": owner, "first_name": "Satıcı"},
                                                     "bot": {"id": bot_id, "is_bot": True, "username": f"Shop{bot_id}Bot"}}}


def test_seller_creates_a_shop_bot_with_one_tap(world):
    from fastapi.testclient import TestClient

    from tests.test_hub import HUB_TOKEN, TOKEN_C, build, hub_hook, text_update
    with TestClient(build(world, managed_bots=True)) as client:
        hub = client.app.state.hub
        hub_hook(client, text_update("/yenimagaza", SELLER2))
        offer = world.bots[HUB_TOKEN].of("sendMessage")[-1]
        button = offer["reply_markup"]["keyboard"][0][0]
        assert button["request_managed_bot"]["request_id"] == 1
        world.managed[200003] = TOKEN_C
        assert hub_hook(client, managed_update(200003)).status_code == 200
        (tenant,) = hub.registry.tenants_of(SELLER2)
        assert tenant["username"] == "shop200003bot" and tenant["owner"] == SELLER2
        assert world.bots[TOKEN_C].of("setWebhook")  # pointed at the hub like a pasted token
        done = [m for m in world.bots[HUB_TOKEN].of("sendMessage") if m.get("reply_markup") == {"remove_keyboard": True}]
        assert done and "hazır" in done[-1]["text"]
        # the same event again (e.g. a token refresh) reconnects quietly
        before = len(world.bots[HUB_TOKEN].of("sendMessage"))
        hub_hook(client, managed_update(200003, update_id=951))
        assert len(world.bots[HUB_TOKEN].of("sendMessage")) == before
        # someone else cannot take the shop over by becoming the bot's owner
        hub_hook(client, managed_update(200003, owner=SELLER, update_id=952))
        assert hub.registry.by_bot(200003)["owner"] == SELLER2


def test_without_managed_bots_the_old_instructions_stay(hub_client, world):
    from tests.test_hub import HUB_TOKEN, hub_hook, text_update
    hub_hook(hub_client, text_update("/yenimagaza", SELLER2))
    message = world.bots[HUB_TOKEN].of("sendMessage")[-1]
    assert "@BotFather" in message["text"] and "keyboard" not in message.get("reply_markup", {})
