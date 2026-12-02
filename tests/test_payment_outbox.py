import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from app.store import Store
from app.outbox_worker import OutboxWorker

class PaymentOutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_then_ack(self):
        store = Store()
        try:
            product = SimpleNamespace(id="p", kind="one_time", title="P", stars=1, content="ok")
            order = store.order(store.create_order(123, product))
            store.add_payment("charge", order, None, False)
            handler = AsyncMock(side_effect=RuntimeError("failure"))
            worker = OutboxWorker(store, handler)
            self.assertEqual(await worker.run_once(), 0)
            self.assertEqual(store.pending_payment_events(), [])
            with store.db:
                store.db.execute("UPDATE payment_outbox SET next_attempt=0")
            handler.side_effect = None
            self.assertEqual(await worker.run_once(), 1)
            self.assertEqual(await worker.run_once(), 0)
        finally:
            store.db.close()
