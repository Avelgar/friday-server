# -*- coding: utf-8 -*-
"""
Тесты жёсткого лимита токенов Antigravity.

Запуск из корня репозитория:
    python3 -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from google.genai import errors as genai_errors

from app.services.ai import antigravity as ag
from app.services.ai.key_pool import GeminiKeyPool

KEYS = ["AIzaTESTKEY0123456789abcdefghij"]


def usage(total=0, inp=0, out=0, cached=0):
    return SimpleNamespace(
        total_tokens=total or None,
        total_input_tokens=inp or None,
        total_output_tokens=out or None,
        total_cached_tokens=cached or None,
    )


def step_start(num):
    return SimpleNamespace(event_type="step.start", event_id=f"e{num}", step=SimpleNamespace(type="model_output"))


def step_stop(num, cumulative=None, step=None):
    return SimpleNamespace(event_type="step.stop", event_id=f"e{num}", usage=cumulative, step_usage=step)


def terminal(status="completed"):
    return SimpleNamespace(
        event_type=f"interaction.{status}",
        event_id="end",
        interaction=SimpleNamespace(status=status, usage=usage(total=10_000), output_text="готово"),
    )


class FakeInteractions:
    def __init__(self, events=None, poll_results=None, final=None):
        self.events = events or []
        self.poll_results = list(poll_results or [])
        self.final = final
        self.cancelled = []
        self.created = []

    def create(self, **kwargs):
        self.created.append(kwargs)
        return SimpleNamespace(id="int-1", environment_id="env-1")

    def get(self, id, stream=False, last_event_id=None):
        if stream:
            if isinstance(self.events, BaseException):
                raise self.events
            return list(self.events)
        if self.poll_results:
            return self.poll_results.pop(0)
        return self.final

    def cancel(self, id):
        self.cancelled.append(id)


class FakeClient:
    def __init__(self, interactions: FakeInteractions):
        self.interactions = interactions
        self.closed = False

    def close(self):
        self.closed = True


def patch_client(interactions: FakeInteractions):
    return mock.patch.object(ag, "create_genai_client", lambda *a, **k: FakeClient(interactions))


class TokenBudgetTests(unittest.TestCase):
    def test_cumulative_and_step_usage(self):
        b = ag.TokenBudget(100_000)
        b.update(usage(total=40_000), usage(total=40_000))
        self.assertEqual(b.cumulative, 40_000)
        self.assertEqual(b.last_step, 40_000)
        self.assertFalse(b.would_exceed_next())

        b.update(usage(total=80_000), usage(total=40_000))
        self.assertEqual(b.cumulative, 80_000)
        self.assertEqual(b.last_step, 40_000)
        # следующий шаг не дешевле предыдущего: 80K + 40K уже за квотой
        self.assertTrue(b.would_exceed_next())

    def test_only_cumulative_usage(self):
        b = ag.TokenBudget(100_000)
        b.update(usage(total=30_000), None)
        b.update(usage(total=70_000), None)
        self.assertEqual(b.cumulative, 70_000)
        self.assertEqual(b.last_step, 40_000)   # прирост с прошлого отчёта
        self.assertTrue(b.would_exceed_next())  # 70K + 40K = 110K > 100K -> стоп

    def test_only_step_usage_is_summed(self):
        b = ag.TokenBudget(100_000)
        b.update(None, usage(total=30_000))
        b.update(None, usage(total=45_000))
        self.assertEqual(b.cumulative, 75_000)
        self.assertEqual(b.last_step, 45_000)
        self.assertTrue(b.would_exceed_next())

    def test_fallback_to_input_plus_output(self):
        b = ag.TokenBudget(100_000)
        b.update(usage(inp=60_000, out=50_000), None)
        self.assertEqual(b.cumulative, 110_000)
        self.assertTrue(b.would_exceed_next())

    def test_never_underestimates(self):
        """Если usage кумулятивный, а step_usage — нет, берём максимум из обоих."""
        b = ag.TokenBudget(100_000)
        b.update(usage(total=50_000), usage(total=20_000))
        self.assertEqual(b.cumulative, 50_000)
        self.assertEqual(b.last_step, 50_000)

    def test_garbage_usage(self):
        b = ag.TokenBudget(100_000)
        b.update(SimpleNamespace(total_tokens="много"), None)
        self.assertEqual(b.cumulative, 0)
        self.assertFalse(b.would_exceed_next())


class ObserveStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancels_before_next_step_exceeds_limit(self):
        events = [
            step_start(1), step_stop(1, usage(total=40_000), usage(total=40_000)),
            step_start(2), step_stop(2, usage(total=80_000), usage(total=40_000)),
            step_start(3), step_stop(3, usage(total=115_000), usage(total=35_000)),
            terminal(),
        ]
        interactions = FakeInteractions(events=events, final=SimpleNamespace(status="cancelled", usage=usage(total=80_000)))
        budget = ag.TokenBudget(100_000)
        with patch_client(interactions):
            interaction, _ = await ag._observe_interaction(KEYS, 0, "int-1", "gemini-x", timeout_sec=5, budget=budget)
        self.assertTrue(budget.exceeded)
        self.assertEqual(interactions.cancelled, ["int-1"])
        self.assertEqual(budget.cumulative, 80_000)   # третий шаг не начат
        self.assertEqual(getattr(interaction, "status", ""), "cancelled")

    async def test_completed_run_is_not_cancelled(self):
        events = [
            step_start(1), step_stop(1, usage(total=20_000), usage(total=20_000)),
            step_start(2), step_stop(2, usage(total=45_000), usage(total=25_000)),
            terminal(),
        ]
        interactions = FakeInteractions(events=events, final=SimpleNamespace(status="completed", usage=usage(total=45_000)))
        budget = ag.TokenBudget(100_000)
        with patch_client(interactions):
            await ag._observe_interaction(KEYS, 0, "int-1", "gemini-x", timeout_sec=5, budget=budget)
        self.assertFalse(budget.exceeded)
        self.assertEqual(interactions.cancelled, [])

    async def test_polling_path_cancels(self):
        unsupported = genai_errors.ClientError(400, {"error": {"code": 400, "message": "unsupported", "status": "INVALID_ARGUMENT"}})
        interactions = FakeInteractions(events=unsupported)
        interactions.poll_results = [
            SimpleNamespace(status="running", steps=[], usage=usage(total=40_000)),
            SimpleNamespace(status="running", steps=[], usage=usage(total=80_000)),
            SimpleNamespace(status="running", steps=[], usage=usage(total=115_000)),
        ]
        budget = ag.TokenBudget(100_000)
        with patch_client(interactions), mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            interaction, _ = await ag._observe_interaction(KEYS, 0, "int-1", "gemini-x", timeout_sec=5, budget=budget)
        self.assertTrue(budget.exceeded)
        self.assertEqual(interactions.cancelled, ["int-1"])
        self.assertEqual(budget.cumulative, 80_000)
        self.assertEqual(getattr(interaction, "status", ""), "running")

    async def test_final_get_failure_after_cancel_does_not_reconnect(self):
        class Flaky(FakeInteractions):
            def get(self, id, stream=False, last_event_id=None):
                if stream:
                    return [
                        step_start(1), step_stop(1, usage(total=60_000), usage(total=60_000)),
                        terminal(),
                    ]
                raise RuntimeError("503 unavailable")

        interactions = Flaky()
        budget = ag.TokenBudget(100_000)
        with patch_client(interactions):
            await ag._observe_interaction(KEYS, 0, "int-1", "gemini-x", timeout_sec=5, budget=budget)
        self.assertTrue(budget.exceeded)
        self.assertEqual(interactions.cancelled, ["int-1"])


class RunAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pool = GeminiKeyPool(KEYS, state_file=os.path.join(self._tmp.name, "state.json"))

    def tearDown(self):
        self._tmp.cleanup()

    async def _run(self, interactions, **kwargs):
        with patch_client(interactions):
            return await ag.run_antigravity_agent(self.pool, KEYS, **kwargs)

    async def test_oversized_prompt_is_not_sent(self):
        interactions = FakeInteractions()
        with self.assertRaises(ag.BudgetExhaustedError):
            await self._run(interactions, prompt_text="x" * 400_000)
        self.assertEqual(interactions.created, [], "запрос к Antigravity не должен уходить")

    async def test_cancel_returns_partial_result(self):
        events = [
            step_start(1), step_stop(1, usage(total=60_000), usage(total=60_000)),
            step_start(2), step_stop(2, usage(total=140_000), usage(total=80_000)),
            terminal(),
        ]
        interactions = FakeInteractions(
            events=events,
            final=SimpleNamespace(status="cancelled", usage=usage(total=60_000), output_text="Сделал игру"),
        )
        result = await self._run(interactions, prompt_text="сделай игру")
        self.assertIn("Сделал игру", result["text"])
        self.assertIn("жёсткому лимиту", result["text"])
        self.assertEqual(interactions.cancelled, ["int-1"])
        self.assertFalse(self.pool.is_usable(0, model="antigravity"), "ключ должен уйти в минутную паузу")

    async def test_cancel_without_output_raises(self):
        events = [
            step_start(1), step_stop(1, usage(total=60_000), usage(total=60_000)),
            step_start(2), step_stop(2, usage(total=140_000), usage(total=80_000)),
            terminal(),
        ]
        interactions = FakeInteractions(
            events=events,
            final=SimpleNamespace(status="cancelled", usage=usage(total=60_000), output_text=""),
        )
        with self.assertRaises(ag.BudgetExhaustedError):
            await self._run(interactions, prompt_text="сделай игру")

    async def test_step_budget_caps_hard_limit(self):
        """Шаг плана получает свою долю бюджета — она и становится потолком."""
        events = [
            step_start(1), step_stop(1, usage(total=20_000), usage(total=20_000)),
            step_start(2), step_stop(2, usage(total=50_000), usage(total=30_000)),
            terminal(),
        ]
        interactions = FakeInteractions(
            events=events,
            final=SimpleNamespace(status="cancelled", usage=usage(total=20_000), output_text="часть"),
        )
        result = await self._run(interactions, prompt_text="шаг плана", max_total_tokens=30_000)
        self.assertIn("жёсткому лимиту 30000", result["text"])
        self.assertEqual(interactions.cancelled, ["int-1"])

    async def test_final_usage_over_limit_is_detected(self):
        """По шагам usage не приходил, превышение видно только в финальном отчёте."""
        events = [step_start(1), terminal()]
        interactions = FakeInteractions(
            events=events,
            final=SimpleNamespace(status="completed", usage=usage(inp=300_000, out=20_000), output_text="готово"),
        )
        result = await self._run(interactions, prompt_text="сделай игру")
        self.assertIn("жёсткому лимиту", result["text"])
        self.assertEqual(interactions.cancelled, [])


if __name__ == "__main__":
    unittest.main()
