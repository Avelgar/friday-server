# -*- coding: utf-8 -*-
"""
Тесты проверки ключей Gemini при старте сервера.

Запуск из корня репозитория:
    python3 -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from google.genai import errors as genai_errors

from app.services.ai import key_health, key_pool
from app.services.ai.key_pool import GeminiKeyPool

try:  # google-genai >= 3.x использует httpx2, более старые — httpx
    import httpx2 as _httpx
except ImportError:  # pragma: no cover
    try:
        import httpx as _httpx
    except ImportError:
        _httpx = None


KEYS = [f"AIzaTESTKEY{i}0123456789abcdefghij" for i in range(6)]
PROBE_MODEL = "models/gemini-2.0-flash"


def api_error(code: int, status: str, message: str, details=None):
    payload = {"error": {"code": code, "message": message, "status": status}}
    if details:
        payload["error"]["details"] = details
    cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return cls(code, payload)


def banned_403():
    return api_error(403, "PERMISSION_DENIED", "The caller does not have permission.")


def rate_limited_429():
    return api_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded for quota metric.")


def model_not_found_404():
    return api_error(404, "NOT_FOUND", "models/x is not found for API version v1beta")


class FakeModels:
    def __init__(self, generate_exc=None, list_exc=None, generate_delay=0.0):
        self.generate_exc = generate_exc
        self.list_exc = list_exc
        self.generate_delay = generate_delay
        self.generate_calls = []
        self.list_calls = []

    def generate_content(self, **kwargs):
        self.generate_calls.append(kwargs)
        if self.generate_delay:
            time.sleep(self.generate_delay)
        if self.generate_exc:
            raise self.generate_exc
        return object()

    def list(self, config=None):
        self.list_calls.append(config)
        if self.list_exc:
            raise self.list_exc
        return iter([object()])


class FakeClient:
    def __init__(self, models: FakeModels):
        self.models = models
        self.closed = False

    def close(self):
        self.closed = True


def fake_factory(behaviour: dict):
    """behaviour: {index: FakeModels} -> подмена create_genai_client."""
    created = {}

    def _create(api_keys, key_index=0, timeout=180000, with_retry_opt=True):
        models = behaviour.get(key_index) or FakeModels()
        client = FakeClient(models)
        created[key_index] = client
        return client

    return _create, created


class CheckKeyTests(unittest.TestCase):
    def _check(self, models: FakeModels, timeout_sec=5.0):
        create, created = fake_factory({0: models})
        with mock.patch.object(key_health, "create_genai_client", create):
            health = key_health.check_key(KEYS, 0, PROBE_MODEL, timeout_sec)
        self.assertTrue(created[0].closed, "клиент должен закрываться")
        return health

    def test_alive(self):
        h = self._check(FakeModels())
        self.assertEqual(h.status, key_health.ALIVE)
        self.assertEqual(h.index, 0)

    def test_banned_on_403(self):
        h = self._check(FakeModels(generate_exc=banned_403()))
        self.assertEqual(h.status, key_health.BANNED)
        self.assertEqual(h.http_code, 403)
        self.assertIn("PERMISSION_DENIED", h.detail)

    def test_banned_on_api_key_invalid(self):
        exc = api_error(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key.")
        h = self._check(FakeModels(generate_exc=exc))
        self.assertEqual(h.status, key_health.BANNED)

    def test_banned_on_zero_quota(self):
        exc = api_error(
            429, "RESOURCE_EXHAUSTED", "Quota exceeded.",
            details=[{"violations": [{"quotaMetric": "x", "quota_limit_value": "0"}]}],
        )
        h = self._check(FakeModels(generate_exc=exc))
        self.assertEqual(h.status, key_health.BANNED)

    def test_rate_limited(self):
        h = self._check(FakeModels(generate_exc=rate_limited_429()))
        self.assertEqual(h.status, key_health.RATE_LIMITED)
        self.assertEqual(h.http_code, 429)

    def test_unknown_on_network_error(self):
        models = FakeModels(generate_exc=ConnectionError("connection refused"), list_exc=ConnectionError("connection refused"))
        h = self._check(models)
        self.assertEqual(h.status, key_health.UNKNOWN)
        self.assertEqual(len(models.list_calls), 1, "должен быть уточняющий запрос models.list")

    def test_alive_via_list_when_model_missing(self):
        models = FakeModels(generate_exc=model_not_found_404())
        h = self._check(models)
        self.assertEqual(h.status, key_health.ALIVE)
        self.assertIn("404", h.detail)

    def test_banned_via_list_when_model_missing(self):
        models = FakeModels(generate_exc=model_not_found_404(), list_exc=banned_403())
        h = self._check(models)
        self.assertEqual(h.status, key_health.BANNED)

    def test_key_is_not_leaked_to_logs(self):
        exc = ConnectionError(f"GET https://generativelanguage.googleapis.com/v1beta/models?key={KEYS[0]} failed")
        h = self._check(FakeModels(generate_exc=exc, list_exc=exc))
        self.assertNotIn(KEYS[0], h.detail)
        self.assertNotIn("AIza", h.detail)
        self.assertIn("key=***", h.detail)


class CheckPoolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self._tmp.name, "key_pool_state.json")

    def tearDown(self):
        self._tmp.cleanup()

    def _pool(self):
        return GeminiKeyPool(KEYS, state_file=self.state_file)

    def _run(self, behaviour, pool=None, **kwargs):
        create, created = fake_factory(behaviour)
        with mock.patch.object(key_health, "create_genai_client", create):
            results = key_health.check_gemini_keys(KEYS, model=PROBE_MODEL, pool=pool, **kwargs)
        return results, created

    def test_empty_keys(self):
        self.assertEqual(key_health.check_gemini_keys([]), [])

    def test_all_keys_checked_in_parallel(self):
        behaviour = {
            0: FakeModels(),
            1: FakeModels(generate_exc=banned_403()),
            2: FakeModels(generate_exc=rate_limited_429()),
            3: FakeModels(generate_exc=ConnectionError("boom"), list_exc=ConnectionError("boom")),
            4: FakeModels(generate_exc=model_not_found_404()),
            5: FakeModels(),
        }
        results, created = self._run(behaviour)
        self.assertEqual([r.index for r in results], list(range(len(KEYS))))
        self.assertEqual(
            [r.status for r in results],
            [
                key_health.ALIVE,
                key_health.BANNED,
                key_health.RATE_LIMITED,
                key_health.UNKNOWN,
                key_health.ALIVE,
                key_health.ALIVE,
            ],
        )
        self.assertEqual(sorted(created), list(range(len(KEYS))))
        self.assertTrue(all(c.closed for c in created.values()))

    def test_banned_key_is_blocked_for_all_models(self):
        pool = self._pool()
        self._run({1: FakeModels(generate_exc=banned_403())}, pool=pool)
        for model in ("antigravity", "gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-2.0-flash"):
            self.assertFalse(pool.is_usable(1, model=model), model)
        self.assertTrue(pool.is_usable(0, model="antigravity"))

    def test_alive_key_is_unblocked(self):
        pool = self._pool()
        pool.mark_dead_all_models(0)
        self.assertFalse(pool.is_usable(0, model="antigravity"))
        self._run({}, pool=pool)
        self.assertTrue(pool.is_usable(0, model="antigravity"))
        self.assertTrue(pool.is_usable(0, model="gemini-4-hydrogen"))

    def test_alive_key_keeps_short_cooldown(self):
        pool = self._pool()
        pool.mark_exhausted(0, duration_seconds=600, model="antigravity")
        self._run({}, pool=pool)
        self.assertFalse(pool.is_usable(0, model="antigravity"), "короткая пауза другого процесса не должна сниматься")

    def test_rate_limited_key_is_paused_only_for_probe_model(self):
        pool = self._pool()
        self._run({2: FakeModels(generate_exc=rate_limited_429())}, pool=pool)
        self.assertFalse(pool.is_usable(2, model="gemini-2.0-flash"))
        self.assertTrue(pool.is_usable(2, model="antigravity"))

    def test_unknown_key_is_left_alone(self):
        pool = self._pool()
        exc = ConnectionError("boom")
        self._run({3: FakeModels(generate_exc=exc, list_exc=exc)}, pool=pool)
        for model in ("antigravity", "gemini-2.0-flash"):
            self.assertTrue(pool.is_usable(3, model=model), model)

    def test_apply_false_does_not_touch_pool(self):
        pool = self._pool()
        self._run({1: FakeModels(generate_exc=banned_403())}, pool=pool, apply=False)
        self.assertTrue(pool.is_usable(1, model="antigravity"))

    def test_mass_ban_is_not_applied(self):
        """Все ключи «забанены» разом — скорее сбой сети/прокси, пул не выводим из строя."""
        pool = self._pool()
        behaviour = {i: FakeModels(generate_exc=banned_403()) for i in range(len(KEYS))}
        results, _ = self._run(behaviour, pool=pool)
        self.assertTrue(all(r.status == key_health.BANNED for r in results))
        for i in range(len(KEYS)):
            self.assertTrue(pool.is_usable(i, model="antigravity"))

    def test_state_is_saved_and_reloaded(self):
        pool = self._pool()
        self._run({1: FakeModels(generate_exc=banned_403())}, pool=pool)
        reloaded = GeminiKeyPool(KEYS, state_file=self.state_file)
        self.assertFalse(reloaded.is_usable(1, model="antigravity"))

    def test_hung_key_does_not_block_forever(self):
        started = time.monotonic()
        results, _ = self._run({0: FakeModels(generate_delay=3.0)}, timeout_sec=0.05)
        self.assertLess(time.monotonic() - started, 2.9)
        self.assertEqual(results[0].status, key_health.UNKNOWN)
        self.assertEqual(results[1].status, key_health.ALIVE)


class StartupHookTests(unittest.TestCase):
    def test_disabled_by_env(self):
        with mock.patch.object(key_health, "KEY_CHECK_ENABLED", False):
            with mock.patch.object(key_health, "check_gemini_keys") as check:
                self.assertIsNone(key_health.run_startup_key_check(KEYS))
                check.assert_not_called()

    def test_never_raises(self):
        with mock.patch.object(key_health, "KEY_CHECK_ENABLED", True):
            with mock.patch.object(key_health, "check_gemini_keys", side_effect=RuntimeError("boom")):
                self.assertEqual(key_health.run_startup_key_check(KEYS), [])


@unittest.skipIf(_httpx is None, "нет httpx/httpx2 — интеграционный тест с SDK пропущен")
class RealSdkTests(unittest.TestCase):
    """Проверка на настоящем google-genai: ответы Gemini подменяются мок-транспортом."""

    RESPONSES = {
        KEYS[0]: (200, {"candidates": [{"content": {"parts": [{"text": "pong"}], "role": "model"}}]}),
        KEYS[1]: (403, {"error": {"code": 403, "message": "The caller does not have permission.", "status": "PERMISSION_DENIED"}}),
        KEYS[2]: (429, {"error": {"code": 429, "message": "Quota exceeded.", "status": "RESOURCE_EXHAUSTED"}}),
        KEYS[3]: (404, {"error": {"code": 404, "message": "model is not found", "status": "NOT_FOUND"}}),
        KEYS[4]: (404, {"error": {"code": 404, "message": "model is not found", "status": "NOT_FOUND"}}),
        KEYS[5]: (500, {"error": {"code": 500, "message": "Internal error.", "status": "INTERNAL"}}),
    }
    LIST_RESPONSES = {
        KEYS[3]: (200, {"models": [{"name": "models/gemini-2.0-flash"}]}),
        KEYS[4]: (403, {"error": {"code": 403, "message": "The caller does not have permission.", "status": "PERMISSION_DENIED"}}),
        KEYS[5]: (500, {"error": {"code": 500, "message": "Internal error.", "status": "INTERNAL"}}),
    }

    def _responder(self, request):
        # google-genai >= 3.x передаёт ключ в заголовке x-goog-api-key, более старые — в query.
        key = request.headers.get("x-goog-api-key") or request.url.params.get("key")
        if request.url.path.endswith("/models"):
            code, body = self.LIST_RESPONSES.get(key, (200, {"models": [{"name": "models/gemini-2.0-flash"}]}))
        else:
            code, body = self.RESPONSES[key]
        return _httpx.Response(code, json=body)

    def test_classification_with_real_sdk(self):
        transport = _httpx.MockTransport(self._responder)
        original = key_pool.build_http_options

        def patched(timeout=60000, with_retry_opt=True):
            options = original(timeout=timeout, with_retry_opt=with_retry_opt)
            options.client_args = {**(options.client_args or {}), "transport": transport}
            return options

        with mock.patch.object(key_pool, "build_http_options", patched):
            results = key_health.check_gemini_keys(KEYS, model=PROBE_MODEL, timeout_sec=5, apply=False)

        self.assertEqual(
            [r.status for r in results],
            [
                key_health.ALIVE,        # 200 на генерацию
                key_health.BANNED,       # 403
                key_health.RATE_LIMITED, # 429
                key_health.ALIVE,        # 404 на модель, но ключ валиден
                key_health.BANNED,       # 404 на модель + 403 на список
                key_health.UNKNOWN,      # 500
            ],
        )
        for r in results:
            self.assertNotIn("AIza", r.detail)


if __name__ == "__main__":
    unittest.main()
