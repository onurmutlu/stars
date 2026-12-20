import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import cli
from app.config import ConfigError, Settings, TEST_DB_PATH, TEST_PRODUCTS_PATH, load_products
from app.main import create_app
from app.store import Store
from app.telegram import BotAPI
from tests.conftest import ADMIN, BUYER, SECRET, TOKEN, headers, hook, make_settings, paid, pre_checkout, text


@pytest.fixture
def env(monkeypatch):
    for key in ("DB_PATH", "PRODUCTS_PATH", "TELEGRAM_BOT_API_MODE", "BUY_URL", "SALE_WEBHOOK_URL", "CHECKOUT_HIZLI_GECIS_URL",
                "CHECKOUT_TAM_GECIS_URL", "CHECKOUT_BAKIM_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in {"BOT_TOKEN": TOKEN, "WEBHOOK_SECRET": SECRET, "WEBAPP_URL": "https://shop.example.com",
                       "SALES_ENABLED": "false"}.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


def test_test_mode_defaults_to_separate_database(env):
    assert not Settings.from_env().telegram_test_environment
    env.setenv("TELEGRAM_BOT_API_MODE", "test")
    settings = Settings.from_env()
    assert settings.telegram_test_environment and settings.db_path == TEST_DB_PATH
    assert settings.products_path == TEST_PRODUCTS_PATH
    products = load_products(settings.products_path)
    assert list(products) == ["sandbox-receipt"]
    assert products["sandbox-receipt"].stars == 1


@pytest.mark.parametrize(("key", "value"), [
    ("TELEGRAM_BOT_API_MODE", "tesst"),
    ("DB_PATH", "./data/shop.sqlite3"),
    ("PRODUCTS_PATH", "./products.json"),
    ("PRODUCTS_PATH", ""),
    ("SALE_WEBHOOK_URL", "https://example.test/sales"),
    ("CHECKOUT_HIZLI_GECIS_URL", "https://example.test/checkout"),
    ("BUY_URL", "https://example.test/purchase"),
])
def test_test_mode_rejects_unsafe_settings(env, key, value):
    env.setenv("TELEGRAM_BOT_API_MODE", "test")
    env.setenv(key, value)
    with pytest.raises(ConfigError):
        Settings.from_env()


def mock_client(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), trust_env=False, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


def api_handler(calls):
    def handle(request):
        assert request.url.host == "api.telegram.org"
        assert request.url.scheme == "https"
        assert request.url.path.startswith(f"/bot{TOKEN}/test/")
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content)
        calls.append((method, payload))
        result = {
            "getMe": {"username": "test_shop"},
            "createInvoiceLink": "https://t.me/$test-invoice",
            "sendMessage": {"message_id": 142},
        }.get(method, True)
        return httpx.Response(200, json={"ok": True, "result": result})
    return handle


def test_setup_routes_to_test_bot_api(monkeypatch):
    calls = []
    mock_client(monkeypatch, api_handler(calls))
    asyncio.run(cli.setup(make_settings(telegram_bot_api_mode="test", db_path=":memory:")))
    assert [name for name, _ in calls] == ["getMe", "setWebhook", "setChatMenuButton", "setMyCommands"]


def test_test_bot_download_uses_test_file_path():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.method == "POST":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "docs/demo.txt", "file_size": 2}})
        return httpx.Response(200, content=b"ok")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            assert await BotAPI(TOKEN, client=client, test_environment=True).download("test-file") == b"ok"
    asyncio.run(run())
    assert seen == [f"/bot{TOKEN}/test/getFile", f"/file/bot{TOKEN}/test/docs/demo.txt"]


def test_test_checkout_delivery_and_refund_use_only_test_api(monkeypatch):
    calls = []
    mock_client(monkeypatch, api_handler(calls))
    db = Store(":memory:")
    app = create_app(make_settings(telegram_bot_api_mode="test", db_path=":memory:",
                                   products_path=TEST_PRODUCTS_PATH),
                     store=db, background=False)
    try:
        with TestClient(app) as client:
            response = client.post("/api/orders", json={"product_id": "sandbox-receipt"}, headers=headers())
            assert response.status_code == 200
            order_id = response.json()["order_id"]
            url = f"/api/orders/{order_id}"
            assert calls[0][0] == "createInvoiceLink" and calls[0][1]["currency"] == "XTR"
            assert calls[0][1]["prices"][0]["amount"] == 1

            assert hook(client, pre_checkout(order_id, amount=1)).status_code == 200
            assert [name for name, _ in calls] == ["createInvoiceLink", "answerPreCheckoutQuery"]
            assert "content" not in client.get(url, headers=headers()).json()

            assert hook(client, paid(order_id, amount=1)).status_code == 200
            assert hook(client, paid(order_id, amount=1, update_id=10)).status_code == 200
            delivery = [payload for name, payload in calls if name == "sendMessage"]
            assert len(delivery) == 1 and delivery[0]["chat_id"] == BUYER
            assert client.get(url, headers=headers()).json()["status"] == "paid"

            assert hook(client, text("/refund ch-1", user_id=ADMIN)).status_code == 200
            assert [payload for name, payload in calls if name == "refundStarPayment"] == [
                {"user_id": BUYER, "telegram_payment_charge_id": "ch-1"}]
            state = client.get(url, headers=headers()).json()
            assert state["status"] == "refunded" and "content" not in state
    finally:
        db.close()
