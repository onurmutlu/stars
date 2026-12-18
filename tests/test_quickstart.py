"""Quick start wizard: one call turns a freshly connected bot into a shop that sells."""
import pytest

from app import quickstart
from app.config import ConfigError
from tests.test_hub import BUYER, SELLER, SELLER2, TOKEN_A, buyer, connect, panel, world, hub_client  # noqa: F401


def start(client, shop_id, user=SELLER, **body):
    payload = {"template": "dijital", "content": "https://example.com/rehber.pdf", "contact": "destekci"} | body
    return client.post(f"/panel/api/shops/{shop_id}/quickstart", json=payload, headers=panel(user))


def test_templates_need_a_panel_session(hub_client):
    assert hub_client.get("/panel/api/templates").status_code == 401
    templates = hub_client.get("/panel/api/templates", headers=panel()).json()
    assert {t["key"] for t in templates} == set(quickstart.TEMPLATES)
    assert all(t["prices"] and t["label"] for t in templates)


def test_quickstart_opens_a_selling_shop(hub_client):
    shop = connect(hub_client).json()
    assert not shop["sales_enabled"] and not shop["products"]
    r = start(hub_client, shop["id"], title="Excel Şablonu", stars=120)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sales_enabled"]
    assert body["support_text"].startswith("Ödeme ve teslimat") and "@destekci" in body["support_text"]
    assert body["terms_text"] == quickstart.TEMPLATES["dijital"].terms
    assert [(p["id"], p["title"], p["stars"]) for p in body["products"]] == [("dijital", "Excel Şablonu", 120)]
    assert body["product_link"] == f"https://t.me/{shop['username']}?start=p_dijital"

    # the buyer sees it right away and can order it
    slug = shop["username"]
    assert [p["id"] for p in hub_client.get(f"/s/{slug}/api/products").json()] == ["dijital"]
    order = hub_client.post(f"/s/{slug}/api/orders", json={"product_id": "dijital"}, headers=buyer(TOKEN_A))
    assert order.status_code == 200, order.text


def test_quickstart_template_defaults(hub_client):
    shop = connect(hub_client).json()
    body = start(hub_client, shop["id"], template="danisma", content="Sana yazacağım.").json()
    product = body["products"][0]
    assert product["title"] == "Birebir Görüşme" and product["stars"] == 750
    assert product["ask"] == "Hangi gün ve saatler uygun?"

    body = start(hub_client, shop["id"], template="destek", content="Teşekkürler").json()
    assert body["products"][1]["flexible"]


def test_quickstart_keeps_texts_the_seller_already_wrote(hub_client):
    shop = connect(hub_client).json()
    hub_client.patch(f"/panel/api/shops/{shop['id']}", headers=panel(),
                     json={"support_text": "Benim destek metnim", "terms_text": "Benim koşullarım"})
    body = start(hub_client, shop["id"], contact=None).json()
    assert body["support_text"] == "Benim destek metnim" and body["terms_text"] == "Benim koşullarım"


def test_second_run_gets_a_fresh_product_id(hub_client):
    shop = connect(hub_client).json()
    start(hub_client, shop["id"])
    body = start(hub_client, shop["id"]).json()
    assert [p["id"] for p in body["products"]] == ["dijital", "dijital-2"]


def test_quickstart_validation_saves_nothing(hub_client):
    shop = connect(hub_client).json()
    assert start(hub_client, shop["id"], contact="").status_code == 400          # no support contact at all
    assert start(hub_client, shop["id"], content="").status_code == 400          # nothing to deliver
    assert start(hub_client, shop["id"], template="yok").status_code == 400
    assert start(hub_client, shop["id"], title="x" * 40).status_code == 400      # product title limit
    detail = hub_client.get(f"/panel/api/shops/{shop['id']}", headers=panel()).json()
    assert not detail["products"] and not detail["sales_enabled"] and not detail["support_text"]


def test_quickstart_respects_plan_limit(hub_client):
    shop = connect(hub_client).json()
    hub_client.hub.registry.db.execute("UPDATE owners SET trial_until=0")  # free plan: 3 products
    for _ in range(3):
        assert start(hub_client, shop["id"]).status_code == 200
    r = start(hub_client, shop["id"])
    assert r.status_code == 400 and "sınır" in r.json()["detail"]


def test_vip_channel_needs_bot_admin_and_can_skip_content(hub_client, world):
    shop = connect(hub_client).json()
    channel = -1001234567890
    r = start(hub_client, shop["id"], template="vip", content="", channel_id=channel)
    assert r.status_code == 400 and "kanal" in r.json()["detail"].lower()
    world.members[(TOKEN_A, channel)] = {"status": "administrator", "can_invite_users": True, "can_restrict_members": True}
    body = start(hub_client, shop["id"], template="vip", content="", channel_id=channel).json()
    product = body["products"][0]
    assert product["kind"] == "subscription" and product["channel_id"] == channel and product["content"]


def test_only_the_owner_can_quickstart(hub_client):
    shop = connect(hub_client).json()
    assert start(hub_client, shop["id"], user=SELLER2).status_code == 404


@pytest.mark.parametrize("raw,expected", [("destekci", "@destekci"), ("@destekci", "@destekci"),
                                          ("mail@site.com", "mail@site.com")])
def test_support_contact_formats(raw, expected):
    assert expected in quickstart.support_text(raw)


def test_support_contact_required():
    with pytest.raises(ConfigError):
        quickstart.support_text("  ")
