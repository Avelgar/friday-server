# -*- coding: utf-8 -*-
"""
Проверка ключей Gemini при запуске сервера.

Отвечает на вопрос «какие API-ключи в выбранном пуле живы, а какие забанены»:
на каждый ключ уходит один минимальный запрос (параллельно, с таймаутом),
ответ классифицируется, а отчёт пишется в лог. Результат сразу применяется
к пулу ключей, чтобы забаненные не попадали в ротацию.

Управление через окружение:
    KEY_CHECK_ON_START = 1|0  — включить/выключить проверку при старте (по умолчанию 1)
    KEY_CHECK_APPLY    = 1|0  — применять результат к пулу ключей (по умолчанию 1)
    KEY_CHECK_TIMEOUT  = 10   — таймаут одного запроса к Gemini, секунды
    KEY_CHECK_MODEL    = ...  — модель для проверки (по умолчанию direct_model из настроек)
"""
import os
import re
import time
import asyncio
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from dataclasses import dataclass

from google.genai import types

from .key_pool import (
    INVALID_KEY_COOLDOWN,
    RATE_LIMIT_COOLDOWN,
    GeminiKeyPool,
    _extract_status_code,
    classify_key_error,
    create_genai_client,
    format_key_label,
)
from .model_config import get_models_config, to_api_model

logger = logging.getLogger("AI_Service")

# Статусы проверки
ALIVE = "alive"                # ключ ответил — им можно работать
BANNED = "banned"              # 401/403/API_KEY_INVALID/нулевая квота — ключ бесполезен
RATE_LIMITED = "rate_limited"  # 429 — ключ валиден, но квота/лимит сейчас исчерпана
UNKNOWN = "unknown"            # сеть/5xx/таймаут — выводов о ключе не делаем

_STATUS_VIEW = {
    ALIVE: ("✅", "ЖИВОЙ"),
    BANNED: ("☠️", "ЗАБАНЕН"),
    RATE_LIMITED: ("⏳", "ЛИМИТ/КВОТА"),
    UNKNOWN: ("❔", "НЕИЗВЕСТНО"),
}

# Модель для проверки, если не задана ни в окружении, ни в настройках сервера.
DEFAULT_PROBE_MODEL = "gemini-2.5-flash-lite"
# Сколько ключей проверяем одновременно.
MAX_PARALLEL_CHECKS = 16


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


KEY_CHECK_ENABLED = _env_flag("KEY_CHECK_ON_START", True)
KEY_CHECK_APPLY = _env_flag("KEY_CHECK_APPLY", True)
KEY_CHECK_TIMEOUT = _env_float("KEY_CHECK_TIMEOUT", 10.0)
KEY_CHECK_MODEL = (os.environ.get("KEY_CHECK_MODEL") or "").strip()


@dataclass
class KeyHealth:
    """Результат проверки одного ключа."""
    index: int
    status: str
    detail: str = ""
    http_code: int | None = None
    elapsed_ms: int = 0

    @property
    def is_alive(self) -> bool:
        return self.status == ALIVE


# --- Безопасность логов ------------------------------------------------------
_KEY_QUERY_RE = re.compile(r"([?&](?:key|api_key)=)[^&\s\"']+", re.IGNORECASE)
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_\-]{8,}")


def _sanitize(text: str) -> str:
    """Убирает из текста ошибки всё, что похоже на API-ключ, и лишние переводы строк."""
    s = _KEY_QUERY_RE.sub(r"\1***", str(text or ""))
    s = _GOOGLE_KEY_RE.sub("***", s)
    return " ".join(s.split())


def _describe_error(exc) -> str:
    """Короткое описание ошибки для лога: HTTP-код, статус и сообщение."""
    code = _extract_status_code(exc)
    status = str(getattr(exc, "status", "") or "").strip()
    message = str(getattr(exc, "message", "") or "").strip() or str(exc or "").strip()
    if not message:
        message = type(exc).__name__
    head = " ".join(str(p) for p in (code, status) if p)
    text = _sanitize(message)
    return (f"{head}: {text}" if head else text)[:200]


# --- Запросы к Gemini --------------------------------------------------------
def _close_client(client) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _probe_generate(client, model: str) -> None:
    """Минимальная генерация: проверяет и валидность ключа, и наличие квоты."""
    client.models.generate_content(
        model=model,
        contents="ping",
        config=types.GenerateContentConfig(max_output_tokens=16),
    )


def _probe_list_models(client) -> None:
    """Запрос без расхода квоты: отличает «ключ валиден» от «ключ забанен»."""
    config = None
    list_config_cls = getattr(types, "ListModelsConfig", None)
    if list_config_cls is not None:
        try:
            config = list_config_cls(page_size=1)
        except Exception:
            config = None
    pager = client.models.list(config=config) if config is not None else client.models.list()
    next(iter(pager), None)  # в старых версиях SDK запрос уходит только при итерации


def _status_from_kind(kind: str | None) -> str:
    if kind == "invalid_key":
        return BANNED
    if kind == "rate_limit":
        return RATE_LIMITED
    return UNKNOWN


def check_key(api_keys: list[str], index: int, model: str, timeout_sec: float | None = None) -> KeyHealth:
    """
    Проверяет один ключ.

    Сначала — минимальная генерация на model. Если ошибка не про ключ (нет модели,
    5xx, сеть), валидность уточняется запросом models.list: так забаненный ключ
    не выглядит «неизвестным» только потому, что для проекта недоступна модель.
    """
    timeout_sec = KEY_CHECK_TIMEOUT if timeout_sec is None else float(timeout_sec)
    started = time.monotonic()
    deadline = started + timeout_sec

    def result(status: str, detail: str = "", code: int | None = None) -> KeyHealth:
        return KeyHealth(index, status, detail, code, int((time.monotonic() - started) * 1000))

    def from_exception(exc) -> KeyHealth:
        return result(_status_from_kind(classify_key_error(exc)), _describe_error(exc), _extract_status_code(exc))

    client = None
    try:
        client = create_genai_client(api_keys, index, timeout=max(1000, int(timeout_sec * 1000)))
        _probe_generate(client, model)
        return result(ALIVE, "ответ получен")
    except Exception as gen_exc:
        if classify_key_error(gen_exc) is not None:
            return from_exception(gen_exc)

        remaining = deadline - time.monotonic()
        if remaining < 1.0:
            return result(
                UNKNOWN,
                f"{_describe_error(gen_exc)} (не хватило времени на уточнение)",
                _extract_status_code(gen_exc),
            )
        try:
            fallback = create_genai_client(api_keys, index, timeout=max(1000, int(remaining * 1000)))
            try:
                _probe_list_models(fallback)
            finally:
                _close_client(fallback)
        except Exception as list_exc:
            if classify_key_error(list_exc) is not None:
                return from_exception(list_exc)
            gen_text = _describe_error(gen_exc)
            list_text = _describe_error(list_exc)
            detail = gen_text if list_text == gen_text else f"{gen_text} / {list_text}"
            return result(UNKNOWN, detail, _extract_status_code(list_exc))
        return result(
            ALIVE,
            f"ключ валиден, но генерация не прошла: {_describe_error(gen_exc)}",
            _extract_status_code(gen_exc),
        )
    finally:
        _close_client(client)


# --- Проверка всего пула -----------------------------------------------------
def _resolve_probe_model(model: str | None = None) -> str:
    name = (model or KEY_CHECK_MODEL or "").strip()
    if not name:
        try:
            name = str(get_models_config().get("direct_model") or "").strip()
        except Exception:
            name = ""
    return to_api_model(name, DEFAULT_PROBE_MODEL)


def _configured_models(probe_model: str) -> list[str]:
    """Модели, для которых забаненный ключ должен быть заблокирован уже на старте."""
    models = {probe_model, "antigravity"}
    try:
        cfg = get_models_config()
        for key in ("direct_model", "router_model", "antigravity_model"):
            value = str(cfg.get(key) or "").strip()
            if value:
                models.add(value)
    except Exception:
        pass
    return sorted(models)


def _apply_to_pool(pool: GeminiKeyPool, keys: list[str], results: list[KeyHealth], model: str) -> None:
    extra_models = _configured_models(model)
    for h in results:
        try:
            if h.status == ALIVE:
                pool.mark_alive(h.index)
            elif h.status == BANNED:
                pool.mark_dead_all_models(
                    h.index,
                    duration_seconds=INVALID_KEY_COOLDOWN,
                    extra_models=extra_models,
                )
            elif h.status == RATE_LIMITED:
                pool.mark_exhausted(h.index, duration_seconds=RATE_LIMIT_COOLDOWN, model=model)
        except Exception as e:
            logger.warning(
                f"⚠️ [Key Check] Не удалось применить результат для {format_key_label(keys, h.index)}: {e}"
            )


def check_gemini_keys(
    api_keys: list[str],
    *,
    model: str | None = None,
    timeout_sec: float | None = None,
    pool: GeminiKeyPool | None = None,
    apply: bool | None = None,
) -> list[KeyHealth]:
    """
    Проверяет все ключи параллельно и возвращает результат по каждому.

    pool + apply=True — сразу применить результат к пулу:
      живой ключ   -> снимается пометка «заблокирован»;
      забаненный   -> блокируется для всех моделей на KEY_INVALID_COOLDOWN;
      лимит/квота  -> пауза на KEY_RATE_COOLDOWN для проверяемой модели;
      неизвестный  -> пул не трогаем (сеть/5xx — выводов о ключе нет).
    """
    keys = list(api_keys or [])
    if not keys:
        logger.error("🔑 [Key Check] Пул API-ключей пуст — проверять нечего, запросы этой роли к Gemini работать не будут.")
        return []

    model = _resolve_probe_model(model)
    timeout_sec = KEY_CHECK_TIMEOUT if timeout_sec is None else float(timeout_sec)
    apply = KEY_CHECK_APPLY if apply is None else bool(apply)

    logger.info(
        f"🔑 [Key Check] Проверяю {len(keys)} ключ(ей) Gemini "
        f"| модель {model} | таймаут {timeout_sec:g}с"
    )

    results: list[KeyHealth] = [KeyHealth(i, UNKNOWN, "проверка не выполнена") for i in range(len(keys))]
    executor = ThreadPoolExecutor(
        max_workers=max(1, min(len(keys), MAX_PARALLEL_CHECKS)),
        thread_name_prefix="keycheck",
    )
    try:
        future_to_index = {
            executor.submit(check_key, keys, i, model, timeout_sec): i
            for i in range(len(keys))
        }
        # Жёсткий дедлайн: в худшем случае на ключ уходит два запроса (генерация + уточнение).
        hard_timeout = timeout_sec * 2 + 2
        done, not_done = futures_wait(future_to_index, timeout=hard_timeout)
        for fut in done:
            idx = future_to_index[fut]
            try:
                results[idx] = fut.result()
            except Exception as e:
                results[idx] = KeyHealth(idx, UNKNOWN, f"сбой проверки: {_describe_error(e)}")
        for fut in not_done:
            idx = future_to_index[fut]
            results[idx] = KeyHealth(idx, UNKNOWN, f"не успел ответить за {hard_timeout:g}с")
    finally:
        # Не ждём «зависшие» потоки: их результат уже не нужен, а у каждого есть свой таймаут.
        executor.shutdown(wait=False, cancel_futures=True)

    for h in results:
        icon, title = _STATUS_VIEW.get(h.status, _STATUS_VIEW[UNKNOWN])
        detail = f" — {h.detail}" if h.detail else ""
        line = f"{icon} [Key Check] {format_key_label(keys, h.index)}: {title} ({h.elapsed_ms} мс){detail}"
        if h.status == BANNED:
            logger.error(line)
        elif h.status in (RATE_LIMITED, UNKNOWN):
            logger.warning(line)
        else:
            logger.info(line)

    counts = Counter(h.status for h in results)
    alive = counts.get(ALIVE, 0)
    banned = counts.get(BANNED, 0)
    limited = counts.get(RATE_LIMITED, 0)
    unknown = counts.get(UNKNOWN, 0)
    summary = (
        f"📊 [Key Check] Итог: живых {alive}, забанено {banned}, "
        f"лимит/квота {limited}, неизвестно {unknown} (всего {len(keys)})"
    )
    if alive:
        logger.info(summary)
    else:
        logger.error(summary + " — нет ни одного живого ключа!")
    if banned:
        logger.error(
            "☠️ [Key Check] Забанены: "
            + ", ".join(format_key_label(keys, h.index) for h in results if h.status == BANNED)
        )

    if pool is not None and apply:
        if banned == len(keys):
            # Массовый «бан» всех ключей разом почти всегда означает проблему сети/прокси
            # (например, прокси отдал 403), а не реальную блокировку. Не выводим пул
            # из строя на сутки: пусть он разбирается с ключами по мере работы.
            logger.error(
                "☠️ [Key Check] Забанены ВСЕ ключи — похоже на сбой сети/прокси, а не на реальный бан. "
                "Пул ключей не трогаю."
            )
        else:
            _apply_to_pool(pool, keys, results, model)
            logger.info("🔑 [Key Check] Результат применён к пулу ключей.")
    elif pool is not None:
        logger.info("🔑 [Key Check] Результат НЕ применён к пулу (KEY_CHECK_APPLY=0).")

    return results


def run_startup_key_check(api_keys: list[str], pool: GeminiKeyPool | None = None) -> list[KeyHealth] | None:
    """
    Проверка ключей при запуске сервера. Возвращает None, если она отключена.

    Ни при каких обстоятельствах не мешает старту: любая ошибка ловится и пишется в лог.
    """
    if not KEY_CHECK_ENABLED:
        logger.info("🔑 [Key Check] Проверка ключей при старте отключена (KEY_CHECK_ON_START=0).")
        return None
    try:
        return check_gemini_keys(api_keys, pool=pool)
    except Exception as e:
        logger.error(f"🔑 [Key Check] Проверка ключей не выполнена: {e}")
        return []


async def run_startup_key_check_async(api_keys: list[str], pool: GeminiKeyPool | None = None):
    """То же самое для асинхронного старта (WS-сервер): проверка идёт в отдельном потоке."""
    return await asyncio.to_thread(run_startup_key_check, api_keys, pool)
