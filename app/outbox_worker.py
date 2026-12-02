"""Single-process outbox consumer. Handler must be idempotent by charge."""
import asyncio
import logging

log = logging.getLogger(__name__)

class OutboxWorker:
    def __init__(self, store, handler):
        self.store, self.handler = store, handler
        self.lock = asyncio.Lock()

    async def run_once(self, limit=100):
        async with self.lock:
            processed = 0
            for event in self.store.pending_payment_events(limit):
                try:
                    await asyncio.wait_for(self.handler(dict(event)), timeout=30)
                except Exception as exc:
                    self.store.fail_payment_event(event["charge"], type(exc).__name__)
                    log.warning("Payment outbox handler failed: %s", type(exc).__name__)
                else:
                    self.store.acknowledge_payment_event(event["charge"])
                    processed += 1
            return processed
