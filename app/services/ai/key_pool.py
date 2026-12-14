# -*- coding: utf-8 -*-
import os
import re
import json
import time
import random
import asyncio
import logging
import functools
import threading
from contextlib import contextmanager
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from google import genai
from google.genai import types

try:
    import fcntl
except ImportError:
    fcntl = None

logger = logging.getLogger("AI_Service")

try:
    from app.config.secrets import DIRECT_GEMINI_KEYS
except ImportError:
    DIRECT_GEMINI_KEYS = []

# Compatibility for callers that still import the original pool name.
GEMINI_KEYS = DIRECT_GEMINI_KEYS

try:
    from app.config.settings import PROXY_URL
except ImportError:
    PROXY_URL = os.environ.get('PROXY_URL') or os.environ.get('HTTPS_PROXY') or os.environ.get('HTTP_PROXY') or ''

if PROXY_URL:
    logger.info(f"🌐 [AI_Service] Используется PROXY: {PROXY_URL.split('@')[-1] if '@' in PROXY_URL else PROXY_URL}")
else:
    logger.info("🌐 [AI_Service] Прямое подключение без прокси (PROXY_URL не задан)")


def _norm_model(model: str) -> str:
    m = (model or "antigravity").strip().lower()
    if m.startswith("models/"):
        m = m[len("models/"):]
    return m


# Стратегия выбора ключа на каждый запрос:
#   freest      — самый свободный (меньше ошибок, меньше использований, дольше не использовался);
#   round_robin — строго по кругу.
KEY_STRATEGY = (os.environ.get("KEY_STRATEGY") or "freest").strip().lower()

# Сколько держать ключ в паузе после ошибки (секунды)
INVALID_KEY_COOLDOWN = float(os.environ.get("KEY_INVALID_COOLDOWN", 86400))  # ключ/проект невалиден
RATE_LIMIT_COOLDOWN = float(os.environ.get("KEY_RATE_COOLDOWN", 900))        # 429 / квота на минуту
# Antigravity: 100K TPM на ключ. После каждого вызова ключ уходит в минуту,
# потому что израсходованный TPM всё равно не даст пройти следующему запросу.
AG_KEY_COOLDOWN = float(os.environ.get("AG_KEY_COOLDOWN", 60))


def mask_key(api_key: str | None) -> str:
    """Безопасный отпечаток ключа для логов: только последние 4 символа."""
    s = str(api_key or "").strip()
    if not s:
        return "<нет ключа>"
    return "…" + s[-4:] if len(s) > 8 else "…" + s[-2:]


def format_key_label(api_keys: list[str], index: int) -> str:
    """Единый формат метки ключа в логах: #3 (№4 из 8) …a1b2."""
    if not api_keys:
        return f"#{index} (№{int(index) + 1} из 0) <нет ключа>"
    if 0 <= int(index) < len(api_keys):
        return f"#{index} (№{int(index) + 1} из {len(api_keys)}) {mask_key(api_keys[index])}"
    return f"#{index} (№{int(index) + 1} из {len(api_keys)}) <индекс вне пула>"


def log_keys_loaded(keys: list[str]) -> None:
    """Пишет в лог номера всех ключей и их последние 4 символа при старте пула."""
    if not keys:
        logger.error("🔑 [Key Pool] Пул API-ключей пуст — запросы этой роли к Gemini работать не будут.")
        return
    parts = [f"#{i} {mask_key(k)}" for i, k in enumerate(keys)]
    logger.info(f"🔑 [Key Pool] Загружено ключей: {len(keys)} | " + ", ".join(parts))


# --- Пул потоков для синхронного genai-клиента -------------------------------
_AI_EXECUTOR = ThreadPoolExecutor(max_workers=64, thread_name_prefix="genai")


def get_ai_executor() -> ThreadPoolExecutor:
    return _AI_EXECUTOR


async def run_in_ai_executor(func, *args, **kwargs):
    """
    То же, что asyncio.to_thread, но в выделенном пуле потоков (не дефолтном).

    Использовать для ЛЮБЫХ вызовов синхронного google-genai: models.generate_content,
    interactions.get / create / cancel, environments.files.*.
    """
    loop = asyncio.get_running_loop()
    call = functools.partial(func, *args, **kwargs)
    return await loop.run_in_executor(_AI_EXECUTOR, call)


def _extract_status_code(exc) -> int | None:
    """Достаёт HTTP-код из исключения google.genai (APIError.code / .status / .response)."""
    for attr in ("status_code", "code", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, bool):
            continue
        if isinstance(val, int) and 100 <= val <= 599:
            return val
        if isinstance(val, str) and val.strip().isdigit() and 100 <= int(val.strip()) <= 599:
            return int(val.strip())

    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if isinstance(code, int) and 100 <= code <= 599:
        return code

    m = re.search(r'"code"\s*:\s*(\d{3})\b', str(exc or ""))
    if m:
        return int(m.group(1))
    return None


_TRANSIENT_MARKERS = (
    "deadline_exceeded",
    "deadline expired",
    "unavailable",
    "overloaded",
    "service unavailable",
    "resource_exhausted",
    "rate limit",
    "too many requests",
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "connection refused",
    "remoteprotocolerror",
    "readtimeout",
    "connecttimeout",
    "server disconnected",
    "temporarily",
)


def is_transient_error(exc) -> bool:
    """
    Глобальная (не про конкретный ключ) временная ошибка бэкенда Gemini/прокси:
    5xx, DEADLINE_EXCEEDED, OVERLOADED, UNAVAILABLE, таймауты и обрывы сети.
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True

    type_names = {c.__name__.lower() for c in type(exc).__mro__}
    if any(("timeout" in n) or ("connecterror" in n) or ("transport" in n) for n in type_names):
        return True

    status = _extract_status_code(exc)
    if status in (500, 502, 503, 504, 529):
        return True

    low = str(exc or "").lower()
    return any(marker in low for marker in _TRANSIENT_MARKERS)


def classify_key_error(exc) -> str | None:
    """
    Классифицирует ошибку ключа по HTTP-коду/официальным маркерам.
    "invalid_key" — ключ/проект бесполезен: 401/403, API_KEY_INVALID, нулевая квота проекта;
    "rate_limit"  — временный лимит: 429/RESOURCE_EXHAUSTED, квота на минуту;
    None          — обычная ошибка (сеть, 5xx, кривой ответ модели), ключ трогать не нужно.
    """
    text = str(exc or "")
    low = text.lower()

    if "'quota_limit_value': '0'" in text:
        return "invalid_key"
    if "api_key_invalid" in low or "api key not valid" in low or "unauthenticated" in low:
        return "invalid_key"

    status = _extract_status_code(exc)
    if status in (401, 403):
        return "invalid_key"
    if status == 429:
        return "rate_limit"

    if "permission_denied" in low and "quota" not in low:
        return "invalid_key"
    if "resource_exhausted" in low or "rate limit" in low or "too many requests" in low:
        return "rate_limit"
    if "quota" in low or "apirequestsperminuteperprojectperregion" in low:
        return "rate_limit"
    return None


class GeminiKeyPool:
    def __init__(self, keys: list[str], state_file: str = "/opt/friday/storage/key_pool_state.json"):
        self.keys = keys or []
        self._state_file = state_file
        self._lock = threading.Lock()
        self._loaded_mtime = -1.0
        # state[model][str(idx)] = {"exhausted_until": float, "used_today": int, "errors_today": int, "last_used": float}
        self._state = {"date": self._today(), "models": {}}
        self._rr: dict[str, int] = {}
        self._load_state_locked(force=True)
        log_keys_loaded(self.keys)

    def _today(self) -> str:
        return datetime.utcnow().strftime("%Y-%m-%d")

    @contextmanager
    def _process_lock(self):
        """Межпроцессная блокировка (WS + HTTP), чтобы процессы не затирали state друг друга."""
        lock_fh = None
        if fcntl is not None and self._state_file:
            try:
                os.makedirs(os.path.dirname(self._state_file), exist_ok=True)
                lock_fh = open(f"{self._state_file}.lock", "a+", encoding="utf-8")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                if lock_fh is not None:
                    try:
                        lock_fh.close()
                    except Exception:
                        pass
                    lock_fh = None
        try:
            self._load_state_locked(force=False)
            yield
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    lock_fh.close()
                except Exception:
                    pass

    def _load_state_locked(self, force: bool = False):
        try:
            if not os.path.exists(self._state_file):
                return
            mtime = os.path.getmtime(self._state_file)
            if not force and mtime == self._loaded_mtime:
                return
            with open(self._state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                self._state = data
                self._loaded_mtime = mtime
                self._ensure_today_locked()
        except Exception as e:
            if force:
                logger.warning(f"⚠️ [Key Pool] Не удалось прочитать state: {e}")

    def _save_state_locked(self):
        try:
            os.makedirs(os.path.dirname(self._state_file), exist_ok=True)
            tmp = f"{self._state_file}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False)
            os.replace(tmp, self._state_file)
            try:
                self._loaded_mtime = os.path.getmtime(self._state_file)
            except Exception:
                self._loaded_mtime = time.time()
        except Exception:
            pass

    def _ensure_today_locked(self):
        today = self._today()
        if self._state.get("date") != today:
            self._state = {"date": today, "models": {}}

    def _entry_locked(self, model: str, key_index: int) -> dict:
        self._ensure_today_locked()
        m = _norm_model(model)
        models_map = self._state.setdefault("models", {})
        m_map = models_map.setdefault(m, {})
        k_str = str(key_index)
        if k_str not in m_map:
            m_map[k_str] = {
                "exhausted_until": 0.0,
                "used_today": 0,
                "errors_today": 0,
                "last_used": 0.0,
            }
        return m_map[k_str]

    def mark_exhausted(self, key_index: int, duration_seconds: float = 3600, model: str = "antigravity"):
        if not self.keys:
            return
        with self._lock, self._process_lock():
            entry = self._entry_locked(model, key_index)
            new_until = time.time() + duration_seconds
            entry["exhausted_until"] = max(float(entry.get("exhausted_until", 0.0)), new_until)
            entry.pop("dead", None)
            entry.pop("ag_reserved", None)
            entry["errors_today"] = int(entry.get("errors_today", 0)) + 1
            self._save_state_locked()
        logger.warning(f"🚫 [Key Pool] ({_norm_model(model)}) Ключ #{key_index} в паузе на {duration_seconds/60:.0f} мин.")

    def reserve_ag_key(self, key_index: int, cooldown: float = 630.0):
        """
        Временная бронь ключа Antigravity ДО вызова API на всё время жизни песочницы.
        Защищает от ситуации, когда параллельный запрос берёт тот же ключ,
        пока первая песочница ещё не завершилась.
        """
        if not self.keys:
            return
        now = time.time()
        with self._lock, self._process_lock():
            entry = self._entry_locked("antigravity", key_index)
            if entry.get("dead"):
                return
            reserve_until = now + float(cooldown)
            if float(entry.get("exhausted_until", 0.0)) < reserve_until:
                entry["exhausted_until"] = reserve_until
                entry["ag_reserved"] = True
            entry["last_used"] = now
            self._save_state_locked()

    def mark_ag_used(self, key_index: int, cooldown: float = None):
        """
        Antigravity израсходовал TPM ключа — уводим его из ротации на минуту.
        Не сокращает более долгий бан (429 / invalid_key), если он уже выставлен.
        """
        if not self.keys:
            return
        secs = AG_KEY_COOLDOWN if cooldown is None else cooldown
        now = time.time()
        new_until = now + secs
        applied = True
        with self._lock, self._process_lock():
            entry = self._entry_locked("antigravity", key_index)
            was_reserved = bool(entry.pop("ag_reserved", False))
            if entry.get("dead"):
                applied = False
            elif was_reserved:
                # Снимаем длинную бронь на время выполнения и ставим реальный кулдаун 60с от завершения
                entry["exhausted_until"] = new_until
            else:
                cur_until = float(entry.get("exhausted_until", 0.0))
                if cur_until <= new_until:
                    entry["exhausted_until"] = new_until
                else:
                    applied = False
            entry["last_used"] = now
            self._save_state_locked()
        if applied:
            logger.info(
                f"⏸️ [Key Pool] Antigravity ключ {format_key_label(self.keys, key_index)} "
                f"в паузе {secs:.0f}с (израсходован TPM)"
            )

    def mark_success(self, key_index: int, model: str = "antigravity"):
        if not self.keys:
            return
        with self._lock, self._process_lock():
            entry = self._entry_locked(model, key_index)
            entry["exhausted_until"] = 0.0
            entry.pop("dead", None)
            entry.pop("ag_reserved", None)
            self._save_state_locked()

    def mark_alive(self, key_index: int):
        """
        Ключ только что подтвердил работоспособность (проверка при старте) —
        снимаем с него пометку «заблокирован» по всем моделям.
        """
        if not self.keys:
            return
        cleared = 0
        with self._lock, self._process_lock():
            self._ensure_today_locked()
            models_map = self._state.setdefault("models", {})
            for m in list(models_map.keys()):
                entry = self._entry_locked(m, key_index)
                if entry.pop("dead", False):
                    entry["exhausted_until"] = 0.0
                    entry.pop("ag_reserved", None)
                    cleared += 1
            if cleared:
                self._save_state_locked()
        if cleared:
            logger.info(
                f"✅ [Key Pool] Ключ {format_key_label(self.keys, key_index)} снова в ротации "
                f"(проверка при старте сняла блокировку)"
            )

    def is_usable(self, key_index: int, model: str = "antigravity") -> bool:
        if not self.keys:
            return True
        if key_index < 0 or key_index >= len(self.keys):
            return False
        with self._lock, self._process_lock():
            entry = self._entry_locked(model, key_index)
            until = float(entry.get("exhausted_until", 0.0))
            if until <= 0:
                return True
            if time.time() >= until:
                entry["exhausted_until"] = 0.0
                entry.pop("ag_reserved", None)
                self._save_state_locked()
                return True
            return False

    def get_best_key(self, model: str = "antigravity", exclude_indices: set[int] = None) -> int:
        """Выбирает самый свежий/неиспользованный живой ключ для конкретной модели."""
        total = len(self.keys)
        if total <= 1:
            return 0

        excluded = exclude_indices or set()
        now = time.time()

        with self._lock, self._process_lock():
            self._ensure_today_locked()
            candidates = [i for i in range(total) if i not in excluded]
            if not candidates:
                candidates = list(range(total))

            usable = []
            for idx in candidates:
                entry = self._entry_locked(model, idx)
                until = float(entry.get("exhausted_until", 0.0))
                if until > now:
                    continue
                if until > 0:
                    entry["exhausted_until"] = 0.0
                    entry.pop("ag_reserved", None)
                usable.append((
                    int(entry.get("errors_today", 0)),
                    int(entry.get("used_today", 0)),
                    float(entry.get("last_used", 0.0)),
                    random.random(),
                    idx
                ))

            if usable:
                usable.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
                chosen = usable[0][4]
            else:
                chosen = min(
                    candidates,
                    key=lambda idx: float(self._entry_locked(model, idx).get("exhausted_until", 0.0))
                )
                chosen_e = self._entry_locked(model, chosen)
                chosen_e["exhausted_until"] = 0.0
                chosen_e.pop("ag_reserved", None)

            chosen_entry = self._entry_locked(model, chosen)
            chosen_entry["used_today"] = int(chosen_entry.get("used_today", 0)) + 1
            chosen_entry["last_used"] = now
            self._save_state_locked()
            return chosen

    def get_next_key(self, exclude_index: int = None, model: str = "antigravity") -> int:
        excl = {exclude_index} if exclude_index is not None else None
        return self.get_best_key(model=model, exclude_indices=excl)

    def pick_key_for_request(self, model: str = "antigravity", avoid_index: int | None = None) -> int:
        total = len(self.keys)
        if total <= 1:
            return 0
        if KEY_STRATEGY == "round_robin":
            return self.next_rotating_key(model=model, avoid_index=avoid_index)
        return self.get_freest_key(model=model)

    def get_freest_key(self, model: str = "antigravity", exclude_indices: set[int] = None) -> int:
        total = len(self.keys)
        if total <= 1:
            return 0

        excluded = exclude_indices or set()
        m = _norm_model(model)
        now = time.time()

        with self._lock, self._process_lock():
            self._ensure_today_locked()
            candidates = [i for i in range(total) if i not in excluded]
            if not candidates:
                candidates = list(range(total))

            models_map = self._state.setdefault("models", {})
            buckets = list(models_map.values())
            scored = []
            for idx in candidates:
                entry_m = self._entry_locked(m, idx)
                until = float(entry_m.get("exhausted_until", 0.0))
                if until > now:
                    continue
                if until > 0:
                    entry_m["exhausted_until"] = 0.0
                    entry_m.pop("ag_reserved", None)

                used_total = 0
                errors_total = 0
                last_used = 0.0
                for per_key in buckets:
                    e = per_key.get(str(idx)) if isinstance(per_key, dict) else None
                    if not isinstance(e, dict):
                        continue
                    used_total += int(e.get("used_today", 0) or 0)
                    errors_total += int(e.get("errors_today", 0) or 0)
                    last_used = max(last_used, float(e.get("last_used", 0.0) or 0.0))
                scored.append((errors_total, used_total, last_used, random.random(), idx))

            if scored:
                scored.sort(key=lambda x: x[:4])
                chosen = scored[0][4]
            else:
                chosen = min(candidates, key=lambda i: float(self._entry_locked(m, i).get("exhausted_until", 0.0)))
                chosen_e = self._entry_locked(m, chosen)
                chosen_e["exhausted_until"] = 0.0
                chosen_e.pop("ag_reserved", None)

            entry = self._entry_locked(m, chosen)
            entry["used_today"] = int(entry.get("used_today", 0)) + 1
            entry["last_used"] = now
            self._save_state_locked()
            return chosen

    def next_rotating_key(self, model: str = "antigravity", avoid_index: int | None = None) -> int:
        """Строгая ротация по кругу: каждый следующий вызов отдаёт следующий живой ключ."""
        total = len(self.keys)
        if total <= 1:
            return 0

        m = _norm_model(model)
        now = time.time()

        with self._lock, self._process_lock():
            start = int(self._rr.get(m, 0)) % total
            order = [(start + step) % total for step in range(total)]

            usable: list[int] = []
            for idx in order:
                entry = self._entry_locked(m, idx)
                until = float(entry.get("exhausted_until", 0.0))
                if until > now:
                    continue
                if until > 0:
                    entry["exhausted_until"] = 0.0
                    entry.pop("ag_reserved", None)
                usable.append(idx)

            if avoid_index is not None and len(usable) > 1 and usable[0] == avoid_index:
                usable.append(usable.pop(0))

            if usable:
                chosen = usable[0]
            else:
                chosen = min(order, key=lambda i: float(self._entry_locked(m, i).get("exhausted_until", 0.0)))
                chosen_e = self._entry_locked(m, chosen)
                chosen_e["exhausted_until"] = 0.0
                chosen_e.pop("ag_reserved", None)

            self._rr[m] = (chosen + 1) % total
            entry = self._entry_locked(m, chosen)
            entry["used_today"] = int(entry.get("used_today", 0)) + 1
            entry["last_used"] = now
            self._save_state_locked()

        logger.info(f"🔁 [Key Pool] Ротация ({m}) -> {format_key_label(self.keys, chosen)}")
        return chosen

    def register_key_error(
        self,
        key_index: int,
        model: str = "antigravity",
        exc=None,
        invalid_cooldown: float = None,
        rate_cooldown: float = None,
    ) -> str | None:
        kind = classify_key_error(exc)
        if kind == "invalid_key":
            self.mark_dead_all_models(
                key_index,
                duration_seconds=INVALID_KEY_COOLDOWN if invalid_cooldown is None else invalid_cooldown,
            )
        elif kind == "rate_limit":
            self.mark_exhausted(
                key_index,
                duration_seconds=RATE_LIMIT_COOLDOWN if rate_cooldown is None else rate_cooldown,
                model=model,
            )
        if kind:
            logger.warning(
                f"⚠️ [Key Pool] Ошибка ключа {format_key_label(self.keys, key_index)} "
                f"({_norm_model(model)}) -> {kind}"
            )
        return kind

    def get_available_key(self, exclude_index: int = None, model: str = "antigravity") -> int:
        return self.get_next_key(exclude_index=exclude_index, model=model)

    def mark_dead_all_models(self, key_index: int, duration_seconds: float = 86400, extra_models=None):
        if not self.keys:
            return
        with self._lock, self._process_lock():
            until = time.time() + duration_seconds
            models_map = self._state.setdefault("models", {})
            all_models = set(models_map.keys()) | {"antigravity", "gemini-3.5-flash-lite"}
            for m in (extra_models or ()):
                if m:
                    all_models.add(_norm_model(m))
            for m in all_models:
                entry = self._entry_locked(m, key_index)
                entry["exhausted_until"] = until
                entry["dead"] = True
                entry.pop("ag_reserved", None)
                entry["errors_today"] = int(entry.get("errors_today", 0)) + 10
            self._save_state_locked()
        logger.error(
            f"☠️ [Key Pool] Ключ #{key_index} заблокирован для ВСЕХ моделей "
            f"на {duration_seconds / 3600:.1f} ч."
        )


def build_http_options(timeout=60000, with_retry_opt: bool = True):
    client_args = {}
    async_client_args = {}
    if PROXY_URL:
        client_args["proxy"] = PROXY_URL
        async_client_args["proxy"] = PROXY_URL

    kwargs = {
        "api_version": "v1beta",
        "timeout": timeout,
        "client_args": client_args or None,
        "async_client_args": async_client_args or None,
    }
    if with_retry_opt and hasattr(types, "HttpRetryOptions"):
        kwargs["retry_options"] = types.HttpRetryOptions(attempts=1)

    return types.HttpOptions(**kwargs)


def create_genai_client(api_keys: list[str], key_index: int = 0, timeout=180000, with_retry_opt: bool = True):
    """Единственная точка, где ключ «ставится» в клиент — здесь же он пишется в лог."""
    if not api_keys:
        raise RuntimeError("Пул API-ключей пуст: задайте ключ в окружении для этой роли")

    try:
        idx = int(key_index)
    except (TypeError, ValueError):
        idx = 0

    if idx < 0 or idx >= len(api_keys):
        logger.error(
            f"🔑 [KEY BIND] Некорректный индекс ключа: запрошен #{key_index}, "
            f"в пуле {len(api_keys)} ключ(ей) — откатываюсь на #0"
        )
        idx = 0

    logger.info(f"🔑 [KEY BIND] {format_key_label(api_keys, idx)}")

    return genai.Client(
        http_options=build_http_options(timeout=timeout, with_retry_opt=with_retry_opt),
        api_key=api_keys[idx]
    )


async def run_generate_content_in_thread(client, timeout_sec: float = None, **gen_kwargs):
    loop = asyncio.get_running_loop()
    call = functools.partial(client.models.generate_content, **gen_kwargs)
    fut = loop.run_in_executor(_AI_EXECUTOR, call)
    try:
        if timeout_sec:
            return await asyncio.wait_for(fut, timeout=timeout_sec)
        return await fut
    except (asyncio.TimeoutError, asyncio.CancelledError):
        fut.cancel()
        raise


def create_live_client(api_keys: list[str], key_index: int = 0):
    """Голос/ Live: по-прежнему ключ #0 по умолчанию, но теперь с логом ключа."""
    if not api_keys:
        raise RuntimeError("Пул API-ключей пуст: задайте ключ в окружении для этой роли")

    idx = int(key_index) if isinstance(key_index, int) and 0 <= int(key_index) < len(api_keys) else 0
    logger.info(f"🎙️ [LIVE KEY BIND] {format_key_label(api_keys, idx)}")

    return genai.Client(
        http_options=build_http_options(timeout=None),
        api_key=api_keys[idx]
    )


def extract_interaction_text(interaction) -> str:
    txt = getattr(interaction, "output_text", None)
    if txt:
        return txt
    steps = getattr(interaction, "steps", None) or []
    for step in reversed(steps):
        content = getattr(step, "content", None) or []
        parts = []
        for item in content:
            t = getattr(item, "text", None)
            if t:
                parts.append(t)
        if parts:
            return "\n".join(parts)
    return ""


def extract_usage_tokens(interaction) -> dict:
    usage = getattr(interaction, "usage", None)
    if not usage:
        return {"input": 0, "cached": 0, "output": 0, "total": 0}
    return {
        "input": int(getattr(usage, "total_input_tokens", 0) or 0),
        "cached": int(getattr(usage, "total_cached_tokens", 0) or 0),
        "output": int(getattr(usage, "total_output_tokens", 0) or 0),
        "total": int(getattr(usage, "total_tokens", 0) or 0),
    }