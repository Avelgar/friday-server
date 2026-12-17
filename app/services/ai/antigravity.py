# -*- coding: utf-8 -*-
import os
import re
import time
import hashlib
import asyncio
import logging
import threading
import urllib.parse
from .key_pool import (
    AG_KEY_COOLDOWN,
    KEY_STRATEGY,
    GeminiKeyPool,
    create_genai_client,
    extract_interaction_text,
    extract_usage_tokens,
    is_transient_error,
    run_in_ai_executor,
)
from .prompts import AGENT_SYSTEM_INSTRUCTION
from .router import _resolve_disk_path, format_stateless_prompt_parts
from .model_config import get_models_config, normalize_model_name

logger = logging.getLogger("AI_Service")
# --- Настройки наблюдения за песочницей ---
AG_INTERACTION_TIMEOUT_SEC = float(os.environ.get("AG_INTERACTION_TIMEOUT_SEC", 600))
AG_POLL_INTERVAL_SEC = max(0.5, float(os.environ.get("AG_POLL_INTERVAL_SEC", 1.0)))
STREAM_MAX_ERRORS = max(1, int(os.environ.get("AG_STREAM_MAX_ERRORS", 4)))
STREAM_RECONNECT_BASE_DELAY = 2.0
SYS_DIRS = {".", "..", "usr", "bin", "lib", "lib64", "lib32", "libx32", "sbin", "proc", "sys", "dev", "etc", "var", "boot", "run", "srv", "snap", "media", "mnt"}

# Лимиты безопасности Antigravity (100K TPM на ключ с учётом кэша!)
AG_MAX_TOTAL_TOKENS = max(1, int(os.environ.get("AG_MAX_TOTAL_TOKENS", 50_000) or 50_000))
AG_HARD_TOKEN_LIMIT = max(1, int(os.environ.get("AG_HARD_TOKEN_LIMIT", 70_000) or 70_000))
AG_HIDDEN_PROMPT_TOKENS = max(0, int(os.environ.get("AG_HIDDEN_PROMPT_TOKENS", 7_000) or 7_000))
AG_MAX_START_TOKENS = max(1, int(os.environ.get("AG_MAX_START_TOKENS", 25_000) or 25_000))

AG_EMBED_SINGLE_MAX_BYTES = 20_000
AG_EMBED_TOTAL_MAX_CHARS = 22_000
_NON_TEXT_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico",
    ".docx", ".xlsx", ".pptx", ".pdf", ".stl", ".obj", ".fbx", ".glb",
    ".zip", ".tar", ".gz", ".7z", ".rar",
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".mp3", ".wav", ".ogg",
    ".exe", ".dll", ".so", ".bin", ".woff", ".woff2", ".ttf",
}
_EMPTY_READY_CODE_RE = re.compile(
    r"\n*ГОТОВЫЙ КОД ДЛЯ ПРАВКИ[^\n]*:\s*```[^\n]*\n\s*```\s*",
    re.IGNORECASE,
)


class BudgetExhaustedError(RuntimeError):
    """Остановка по потолку max_total_tokens."""


def _usage_tokens(usage) -> int:
    if usage is None:
        return 0

    def _num(name: str) -> int:
        try:
            return int(getattr(usage, name, 0) or 0)
        except (TypeError, ValueError):
            return 0

    total = _num("total_tokens")
    if total > 0:
        return total
    return _num("total_input_tokens") + _num("total_output_tokens")


class TokenBudget:
    def __init__(self, limit: int):
        self.limit = max(1, int(limit))
        self.cumulative = 0
        self.last_step = 0
        self.exceeded = False
        self._sum_steps = 0
        self._prev = 0

    def update(self, usage=None, step_usage=None) -> None:
        step_total = _usage_tokens(step_usage)
        self._sum_steps += step_total
        reported = max(_usage_tokens(usage), self._sum_steps)
        if reported > self.cumulative:
            self.cumulative = reported
        self.last_step = max(step_total, self.cumulative - self._prev)
        self._prev = self.cumulative

    def would_exceed_next(self) -> bool:
        projected_next = max(self.last_step, self.cumulative // 2 if self.cumulative else 0)
        return self.cumulative >= self.limit or (self.cumulative + projected_next) > self.limit


def _approx_tokens(text: str) -> int:
    return max(0, (len(text or "") + 2) // 3)


def _clean_empty_ready_code_block(prompt_text: str) -> str:
    return _EMPTY_READY_CODE_RE.sub("\n", prompt_text or "").strip()


def _filter_ag_history(recent_history: list | None) -> list:
    """В песочнице достаточно последней короткой реплики пользователя — остальное уже есть в # Задача этого шага."""
    for m in reversed(recent_history or []):
        if m.get("role") == "user":
            txt = (m.get("text") or "").strip()
            if txt and txt.lower() not in ("выполнить план", "да, выполнить план"):
                return [{"role": "user", "text": txt[:600]}]
    return []


def _local_manifest_sha256(file_manifest: list | None, rel_path: str) -> str | None:
    norm_target = re.sub(r"^(\./)+", "", str(rel_path or "").strip().replace("\\", "/")).lstrip("/")
    for f in (file_manifest or []):
        p = re.sub(r"^(\./)+", "", str(f.get("path") or "").strip().replace("\\", "/")).lstrip("/")
        if p == norm_target:
            dp = _resolve_disk_path(f)
            if dp and os.path.isfile(dp):
                try:
                    with open(dp, "rb") as fh:
                        return hashlib.sha256(fh.read()).hexdigest()
                except Exception:
                    return None
    return None


def _build_embedded_target_files(
    file_manifest: list | None,
    selected_files: list | None,
) -> tuple[str, bool]:
    if not file_manifest:
        return "", False

    selected_norm = {
        re.sub(r"^(\./)+", "", f.strip().replace("\\", "/")).lstrip("/")
        for f in (selected_files or [])
        if f and f.strip()
    }
    if not selected_norm:
        return "", False

    priority = [f for f in file_manifest if f.get("path") in selected_norm]
    siblings = [f for f in file_manifest if f.get("path") not in selected_norm]
    ordered = priority + siblings[:2]

    blocks: list[str] = []
    embedded_paths: set[str] = set()
    used_chars = 0

    for f in ordered:
        rel_path = f.get("path") or ""
        ext = os.path.splitext(rel_path)[1].lower()
        if ext in _NON_TEXT_EXTS:
            continue
        is_target = rel_path in selected_norm
        max_bytes = AG_EMBED_SINGLE_MAX_BYTES if is_target else 7_000
        if int(f.get("size", 0) or 0) > max_bytes:
            continue

        disk_p = _resolve_disk_path(f)
        if not disk_p:
            continue
        try:
            with open(disk_p, "rb") as fh:
                raw = fh.read()
            if len(raw) > max_bytes or b"\x00" in raw[:4096]:
                continue
            lines = raw.decode("utf-8", errors="replace").splitlines()
            numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, start=1))
        except Exception:
            continue

        tag = " [ЦЕЛЕВОЙ ФАЙЛ]" if is_target else " [КОНТЕКСТ ПРОЕКТА]"
        block = f"=== {rel_path}{tag} ===\n{numbered}"
        if used_chars + len(block) > AG_EMBED_TOTAL_MAX_CHARS:
            continue
        blocks.append(block)
        embedded_paths.add(rel_path)
        used_chars += len(block)

    if not blocks:
        return "", False

    all_selected_embedded = all(p in embedded_paths for p in selected_norm)
    header = (
        "# Содержимое файлов (уже прочитано — НЕ трать ход на `sed`/`cat`, "
        "сразу скачивай `curl -o`, правь Python-ом и прогоняй проверку):"
    )
    return header + "\n\n" + "\n\n".join(blocks), all_selected_embedded


def _describe_step(step) -> str:
    stype = getattr(step, "type", None) or getattr(step, "step_type", None) or type(step).__name__
    content = getattr(step, "content", None) or []
    preview = ""
    if isinstance(content, list) and content:
        first = content[0]
        preview = (
            getattr(first, "text", None)
            or getattr(first, "name", None)
            or getattr(first, "command", None)
            or ""
        )
    preview = str(preview).replace("\n", " ").strip()[:80]
    return f"{stype}: {preview}" if preview else str(stype)


def _sanitize_sync_path(raw_path: str) -> str | None:
    p = raw_path.strip().replace("\\", "/")
    p = re.sub(r"^(\./)+", "", p).lstrip("/")
    if not p or p in (".", "..", "...") or set(p) <= {".", "/"}:
        return None
    if ".." in p.split("/"):
        return None
    return p


def _extract_and_normalize_sync_tags(output_text: str) -> tuple[str, list[str]]:
    text = output_text or ""
    found: list[str] = []

    def _norm_bracket(m):
        clean = _sanitize_sync_path(m.group(1))
        if clean:
            if clean not in found:
                found.append(clean)
            return f"[SYNC: {clean}]"
        return m.group(0)

    text = re.sub(r"\[SYNC:\s*([^\]]+)\]", _norm_bracket, text, flags=re.IGNORECASE)

    if not found:
        def _norm_bare(m):
            clean = _sanitize_sync_path(m.group(1))
            if clean and ("." in os.path.basename(clean) or "/" in clean):
                if clean not in found:
                    found.append(clean)
                return f"[SYNC: {clean}]"
            return m.group(0)

        text = re.sub(r"(?im)^\s*sync:\s*([^\s,\]]+)\s*$", _norm_bare, text)

    return text, found


def _extract_text_any(interaction, streamed_fallback: str = "") -> str:
    txt = extract_interaction_text(interaction)
    if txt and txt.strip():
        return txt
    outputs = getattr(interaction, "outputs", None) or []
    parts = []
    for out in outputs:
        t = getattr(out, "text", None)
        if not t and isinstance(out, dict):
            t = out.get("text")
        if t:
            parts.append(t)
    if parts:
        return "\n".join(parts)
    if streamed_fallback and streamed_fallback.strip():
        return streamed_fallback.strip()
    return ""


async def _cancel_interaction_safe(api_keys: list[str], key_index: int, interaction_id: str):
    try:
        c = create_genai_client(api_keys, key_index, timeout=10000, with_retry_opt=False)
        await asyncio.wait_for(run_in_ai_executor(c.interactions.cancel, id=interaction_id), timeout=10.0)
        logger.info(f"🛑 [GOOGLE CANCELLED] Отменили {interaction_id}")
    except Exception:
        pass


async def _observe_interaction(
    api_keys: list[str],
    assigned_key: int,
    interaction_id: str,
    ag_model: str,
    status_callback=None,
    timeout_sec: float = 300.0,
    budget: TokenBudget | None = None,
) -> tuple[object, object, str]:
    loop = asyncio.get_running_loop()
    start_ts = time.monotonic()
    deadline = start_ts + timeout_sec
    last_event_id = None
    live_step_num = 0
    current_step_type = ""
    streamed_text_parts: list[str] = []
    consecutive_errors = 0
    use_streaming = True
    stream_client = None

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Песочница ({ag_model}) не завершилась за {int(timeout_sec)} секунд.")

        if not use_streaming:
            poll_client = create_genai_client(api_keys, assigned_key, timeout=60000)
            logged_steps = 0
            poll_count = 0
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Песочница ({ag_model}) зависла дольше {int(timeout_sec)} секунд.")
                await asyncio.sleep(AG_POLL_INTERVAL_SEC)
                poll_count += 1
                try:
                    interaction = await asyncio.wait_for(
                        run_in_ai_executor(poll_client.interactions.get, id=interaction_id),
                        timeout=25.0,
                    )
                    consecutive_errors = 0
                except asyncio.CancelledError:
                    raise
                except Exception as pe:
                    consecutive_errors += 1
                    logger.warning(f"⚠️ [POLL RETRY {consecutive_errors}/8] Ключ #{assigned_key}: {pe}")
                    if consecutive_errors >= 8:
                        raise
                    await asyncio.sleep(2.0)
                    continue

                steps = getattr(interaction, "steps", None) or []
                while logged_steps < len(steps):
                    logger.info(f"🧩 [ANTIGRAVITY STEP #{logged_steps + 1}] {_describe_step(steps[logged_steps])}")
                    logged_steps += 1

                if budget is not None:
                    budget.update(getattr(ev, "usage", None), getattr(ev, "step_usage", None))
                    # На финальном model_output следующего витка уже нет — отменяем, только если 70K уже реально пробиты
                    should_stop = (
                        budget.cumulative > budget.limit
                        if current_step_type == "model_output"
                        else budget.would_exceed_next()
                    )
                    if should_stop:
                        budget.exceeded = True
                        logger.error(
                            f"🛑 [AG HARD LIMIT] Запуск {interaction_id} остановлен: потрачено "
                            f"{budget.cumulative} ток., последний шаг {budget.last_step}, "
                            f"лимит {budget.limit}"
                        )
                        await _cancel_interaction_safe(api_keys, assigned_key, interaction_id)
                        return interaction, None, "".join(streamed_text_parts)

                status_raw = str(getattr(interaction, "status", "")).lower().strip()
                elapsed = time.monotonic() - start_ts
                if poll_count % 12 == 0:
                    logger.info(f"⏳ [ANTIGRAVITY POLLING] Статус: {status_raw} ({elapsed:.0f}с)")
                if status_callback:
                    await status_callback({"status": f"Агент работает ({elapsed:.0f}с)..."})
                if status_raw in ("completed", "incomplete", "failed", "cancelled") or any(k in status_raw for k in ("complete", "fail", "cancel")):
                    return interaction, None, "".join(streamed_text_parts)

        event_queue: asyncio.Queue = asyncio.Queue()
        stop_event = threading.Event()
        stream_holder = {"stream": None}

        if stream_client is None:
            stream_client = create_genai_client(api_keys, assigned_key, timeout=120000, with_retry_opt=False)
        sc = stream_client

        def _stream_worker():
            try:
                get_kwargs = {"id": interaction_id, "stream": True}
                if last_event_id:
                    get_kwargs["last_event_id"] = last_event_id
                s = sc.interactions.get(**get_kwargs)
                stream_holder["stream"] = s
                for ev in s:
                    if stop_event.is_set():
                        break
                    try:
                        loop.call_soon_threadsafe(event_queue.put_nowait, ("event", ev))
                    except RuntimeError:
                        break
                try:
                    loop.call_soon_threadsafe(event_queue.put_nowait, ("eof", None))
                except RuntimeError:
                    pass
            except Exception as ex:
                try:
                    loop.call_soon_threadsafe(event_queue.put_nowait, ("err", ex))
                except RuntimeError:
                    pass
            finally:
                try:
                    if stream_holder["stream"] and hasattr(stream_holder["stream"], "close"):
                        stream_holder["stream"].close()
                except Exception:
                    pass

        worker_task = asyncio.create_task(run_in_ai_executor(_stream_worker))
        event_interaction = None
        got_terminal_event = False

        try:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Песочница ({ag_model}) не завершилась за {int(timeout_sec)} секунд.")
                try:
                    kind, payload = await asyncio.wait_for(event_queue.get(), timeout=min(10.0, rem))
                except asyncio.TimeoutError:
                    elapsed = time.monotonic() - start_ts
                    if status_callback:
                        await status_callback({"status": f"Агент работает ({elapsed:.0f}с, шагов: {live_step_num})..."})
                    continue

                if kind == "event":
                    consecutive_errors = 0
                    ev = payload
                    eid = getattr(ev, "event_id", None)
                    if eid:
                        last_event_id = eid

                    etype = str(getattr(ev, "event_type", "") or "").lower()
                    elapsed = time.monotonic() - start_ts

                    if etype == "step.start":
                        live_step_num += 1
                        step_obj = getattr(ev, "step", None)
                        current_step_type = str(getattr(step_obj, "type", None) or "step").lower()
                        logger.info(f"🧩 [AG LIVE #{live_step_num}] Старт: {current_step_type} ({elapsed:.0f}с)")
                        if status_callback:
                            await status_callback({"status": f"Шаг #{live_step_num}: {current_step_type} ({elapsed:.0f}с)..."})

                    elif etype == "step.delta":
                        delta = getattr(ev, "delta", None)
                        if delta is not None:
                            dtype = str(getattr(delta, "type", "") or "").lower()
                            dtext = getattr(delta, "text", None)
                            if dtext and dtype != "thought_summary" and (dtype == "text" or current_step_type == "model_output"):
                                streamed_text_parts.append(str(dtext))

                    elif etype == "step.stop":
                        u = getattr(ev, "usage", None) or getattr(ev, "step_usage", None)
                        if u:
                            inp = getattr(u, "total_input_tokens", None) or 0
                            cac = getattr(u, "total_cached_tokens", None) or 0
                            out = getattr(u, "total_output_tokens", None) or 0
                            tot = getattr(u, "total_tokens", None) or 0
                            logger.info(f"   ↳ [STEP #{live_step_num} TOKENS] in={inp} cached={cac} out={out} total={tot}")

                        if budget is not None:
                            budget.update(getattr(ev, "usage", None), getattr(ev, "step_usage", None))
                            if budget.would_exceed_next():
                                budget.exceeded = True
                                logger.error(
                                    f"🛑 [AG HARD LIMIT] Запуск {interaction_id} остановлен на шаге "
                                    f"#{live_step_num}: потрачено {budget.cumulative} ток., "
                                    f"последний шаг {budget.last_step}, лимит {budget.limit}"
                                )
                                await _cancel_interaction_safe(api_keys, assigned_key, interaction_id)
                                got_terminal_event = True
                                break

                    elif etype in ("interaction.completed", "interaction.incomplete", "interaction.failed", "interaction.cancelled"):
                        event_interaction = getattr(ev, "interaction", None)
                        got_terminal_event = True
                        logger.info(f"🏁 [ANTIGRAVITY STREAM DONE] {etype} ({elapsed:.0f}с)")
                        break

                elif kind == "eof":
                    break

                elif kind == "err":
                    err_obj = payload
                    err_low = str(err_obj).lower()
                    err_status = getattr(err_obj, "code", None) or getattr(err_obj, "status_code", None)
                    try:
                        err_status = int(err_status)
                    except (TypeError, ValueError):
                        err_status = None

                    client_error = (
                        err_status is not None and 400 <= err_status < 500 and err_status != 429
                    ) or any(
                        w in err_low
                        for w in (
                            "invalid_argument",
                            "invalid_request",
                            "precondition",
                            "failed_precondition",
                            "unexpected keyword",
                            "not implemented",
                            "unsupported",
                        )
                    )
                    if client_error:
                        logger.warning(
                            f"⚠️ [STREAM UNSUPPORTED] {type(err_obj).__name__}: {str(err_obj)[:200]} "
                            f"→ переключаемся на polling без last_event_id"
                        )
                        use_streaming = False
                        last_event_id = None
                        consecutive_errors = 0
                        break

                    consecutive_errors += 1
                    transient = is_transient_error(err_obj)
                    logger.warning(
                        f"⚠️ [STREAM RECONNECT {consecutive_errors}/{STREAM_MAX_ERRORS}] "
                        f"{'временная ошибка' if transient else 'ошибка'}: {str(err_obj)[:200]}"
                    )
                    if consecutive_errors >= STREAM_MAX_ERRORS:
                        logger.warning("⚠️ [STREAM GIVE UP] Слишком много обрывов стрима → polling")
                        use_streaming = False
                        last_event_id = None
                        break
                    delay = min(STREAM_RECONNECT_BASE_DELAY * (2 ** (consecutive_errors - 1)), 10.0)
                    await asyncio.sleep(min(delay, max(0.5, deadline - time.monotonic() - 1.0)))
                    break

        finally:
            stop_event.set()
            try:
                if stream_holder["stream"] and hasattr(stream_holder["stream"], "close"):
                    stream_holder["stream"].close()
            except Exception:
                pass
            if not worker_task.done():
                worker_task.cancel()
                try:
                    await worker_task
                except BaseException:
                    pass

        checked = None
        try:
            check_client = create_genai_client(api_keys, assigned_key, timeout=30000)
            checked = await asyncio.wait_for(run_in_ai_executor(check_client.interactions.get, id=interaction_id), timeout=25.0)
            if got_terminal_event and checked is not None:
                c_steps = getattr(checked, "steps", None) or []
                c_txt = _extract_text_any(checked, streamed_fallback="".join(streamed_text_parts))
                if not c_steps and not c_txt.strip() and not (budget and budget.exceeded):
                    await asyncio.sleep(1.5)
                    checked = await asyncio.wait_for(
                        run_in_ai_executor(check_client.interactions.get, id=interaction_id),
                        timeout=25.0,
                    )
        except Exception as ge:
            logger.warning(f"⚠️ [GET FINAL INTERACTION ERR] {ge}")

        final_obj = checked or event_interaction
        if final_obj is not None:
            st_raw = str(getattr(final_obj, "status", "")).lower().strip()
            if got_terminal_event or st_raw in ("completed", "incomplete", "failed", "cancelled") or any(k in st_raw for k in ("complete", "fail", "cancel")):
                return final_obj, event_interaction, "".join(streamed_text_parts)

        if budget is not None and budget.exceeded:
            return final_obj, event_interaction, "".join(streamed_text_parts)

        await asyncio.sleep(1.5)


async def run_antigravity_agent(
    key_pool: GeminiKeyPool,
    api_keys: list[str],
    prompt_text: str,
    status_callback=None,
    assigned_key: int = None,
    chat_uid: str = None,
    recent_history: list = None,
    project_tree: str = None,
    file_manifest: list = None,
    selected_files: list = None,
    line_ranges: str = "",
    need_network: bool = False,
    max_total_tokens: int = AG_MAX_TOTAL_TOKENS,
    per_request_key: bool = True,
    **kwargs,
):
    model_tag = "antigravity"
    if per_request_key:
        assigned_key = key_pool.pick_key_for_request(model=model_tag, avoid_index=assigned_key)
    elif assigned_key is None or not key_pool.is_usable(assigned_key, model=model_tag):
        assigned_key = key_pool.get_best_key(model=model_tag)

    ag_model = normalize_model_name(get_models_config()["antigravity_model"])

    effective_prompt = _clean_empty_ready_code_block(prompt_text)
    embedded_block, all_targets_embedded = _build_embedded_target_files(file_manifest, selected_files)

    if line_ranges and line_ranges.strip() and not all_targets_embedded:
        effective_prompt = f"{effective_prompt}\n\nСТРОКИ ДЛЯ ЧТЕНИЯ (используй sed -n, не выводи весь файл): {line_ranges.strip()}"

    parts = format_stateless_prompt_parts(
        prompt_text=effective_prompt,
        recent_history=_filter_ag_history(recent_history),
        project_tree=project_tree,
        file_manifest=file_manifest,
        selected_files=selected_files,
        embedded_files_block=embedded_block,
    )
    full_input = parts["full_text"]

    sys_tok = _approx_tokens(AGENT_SYSTEM_INSTRUCTION)
    tree_tok = _approx_tokens(parts["tree"])
    man_tok = _approx_tokens(parts["manifest"])
    files_tok = _approx_tokens(parts["files"])
    hist_tok = _approx_tokens(parts["history"])
    task_tok = _approx_tokens(parts["task"])
    est_visible = max(500, sys_tok + tree_tok + man_tok + files_tok + hist_tok + task_tok)
    est_tokens = est_visible + AG_HIDDEN_PROMPT_TOKENS

    safe_api_max_tokens = max(1, min(int(max_total_tokens or AG_MAX_TOTAL_TOKENS), AG_HARD_TOKEN_LIMIT))
    hard_limit = AG_HARD_TOKEN_LIMIT
    start_limit = min(hard_limit, AG_MAX_START_TOKENS)

    logger.info(
        "📤 [AG PAYLOAD BREAKDOWN]\n"
        f"   модель={ag_model} | api_max_total_tokens={safe_api_max_tokens} | hard_limit={hard_limit} | key=#{assigned_key} | network={need_network}\n"
        f"   ├─ system_instruction: {len(AGENT_SYSTEM_INSTRUCTION)} симв. (~{sys_tok} ток.)\n"
        f"   ├─ дерево проекта:     {len(parts['tree'])} симв. (~{tree_tok} ток.)\n"
        f"   ├─ список curl:        {len(parts['manifest'])} симв. (~{man_tok} ток.)\n"
        f"   ├─ вложено файлов:     {len(parts['files'])} симв. (~{files_tok} ток.)\n"
        f"   ├─ история:            {len(parts['history'])} симв. (~{hist_tok} ток.)\n"
        f"   ├─ запрос:             {len(parts['task'])} симв. (~{task_tok} ток.)\n"
        f"   ├─ скрытый промпт API: ~{AG_HIDDEN_PROMPT_TOKENS} ток.\n"
        f"   └─ ОЦЕНКА СТАРТА (in): ~{est_tokens} ток. (порог старта {start_limit})"
    )
    logger.info(f"=== [AG SYSTEM INSTRUCTION] ===\n{AGENT_SYSTEM_INSTRUCTION}")
    logger.info(f"=== [AG INPUT] ===\n{full_input}")

    tools = [{"type": "code_execution"}]
    if need_network:
        tools.extend([{"type": "google_search"}, {"type": "url_context"}])

    if est_tokens > start_limit:
        raise BudgetExhaustedError(
            f"Стартовый запрос ~{est_tokens} ток. (включая скрытый промпт) больше безопасного порога "
            f"{start_limit} ток. — запрос к Antigravity не отправлен, чтобы не пробить 100K TPM."
        )
    if est_tokens * 3 > hard_limit:
        logger.warning(
            f"⚠️ [AG HARD LIMIT] Стартовый промпт ~{est_tokens} ток. — на 3 витка может не хватить "
            f"безопасного лимита {hard_limit} ток."
        )
    budget = TokenBudget(hard_limit)

    new_interaction_id = None
    reserved = False
    key_errored = False
    ag_cooldown_applied = False

    req_kwargs = {
        "agent": "antigravity-preview-09-2026",
        "background": True,
        "system_instruction": AGENT_SYSTEM_INSTRUCTION,
        "tools": tools,
        "agent_config": {
            "type": "antigravity",
            "model": ag_model,
            "max_total_tokens": str(safe_api_max_tokens),
        },
        "environment": {
            "type": "remote",
        },
        "input": full_input,
    }

    try:
        tried_keys: set[int] = set()
        total_keys = len(api_keys or [])
        max_create_attempts = max(1, min(total_keys, 5))
        interaction = None
        last_create_err = None

        for create_attempt in range(max_create_attempts):
            if create_attempt > 0:
                usable = [
                    i for i in range(total_keys)
                    if i not in tried_keys and key_pool.is_usable(i, model=model_tag)
                ]
                if not usable:
                    raise last_create_err
                if KEY_STRATEGY == "round_robin":
                    assigned_key = key_pool.next_rotating_key(model=model_tag, avoid_index=assigned_key)
                    if assigned_key in tried_keys or not key_pool.is_usable(assigned_key, model=model_tag):
                        assigned_key = usable[0]
                else:
                    assigned_key = key_pool.get_freest_key(model=model_tag, exclude_indices=tried_keys)
                    if assigned_key in tried_keys:
                        assigned_key = usable[0]

            tried_keys.add(assigned_key)
            reserved = False
            key_errored = False

            try:
                key_pool.reserve_ag_key(
                    assigned_key,
                    cooldown=max(AG_INTERACTION_TIMEOUT_SEC + 30.0, AG_KEY_COOLDOWN),
                )
                reserved = True

                if status_callback:
                    await status_callback({"status": f"Запуск песочницы ({ag_model}, ключ #{assigned_key})..."})

                create_client = create_genai_client(api_keys, assigned_key, timeout=25000)
                interaction = await asyncio.wait_for(
                    run_in_ai_executor(create_client.interactions.create, **req_kwargs),
                    timeout=30.0
                )
                break
            except Exception as ce:
                last_create_err = ce
                kind = key_pool.register_key_error(assigned_key, model=model_tag, exc=ce)
                key_errored = bool(kind)
                if not key_errored and reserved:
                    key_pool.mark_ag_used(assigned_key, cooldown=15.0)
                reserved = False

                retryable = (kind in ("invalid_key", "rate_limit")) or is_transient_error(ce)
                if retryable and create_attempt + 1 < max_create_attempts:
                    logger.warning(
                        f"🔁 [AG CREATE RETRY {create_attempt + 1}/{max_create_attempts}] "
                        f"Ключ #{assigned_key} не смог создать песочницу ({kind or type(ce).__name__}) — пробуем другой..."
                    )
                    await asyncio.sleep(0.5 if kind == "invalid_key" else 1.5)
                    continue
                raise

        new_interaction_id = interaction.id
        env_id = interaction.environment_id
        logger.info(f"🆔 [GOOGLE CREATED] interaction_id={new_interaction_id} | env_id={env_id}")

        if status_callback:
            await status_callback({"status": f"Агент запущен ({ag_model})...", "interaction_id": new_interaction_id})

        interaction, event_interaction, streamed_text = await _observe_interaction(
            api_keys=api_keys,
            assigned_key=assigned_key,
            interaction_id=new_interaction_id,
            ag_model=ag_model,
            status_callback=status_callback,
            timeout_sec=AG_INTERACTION_TIMEOUT_SEC,
            budget=budget,
        )

        status_raw = str(getattr(interaction, "status", "") or getattr(event_interaction, "status", "")).lower().strip()
        usage = extract_usage_tokens(interaction)
        if usage["total"] == 0 and event_interaction is not None:
            ev_usage = extract_usage_tokens(event_interaction)
            if ev_usage["total"] > 0:
                usage = ev_usage
        new_in = max(0, usage["input"] - usage["cached"])

        logger.info(
            f"📊 [AG FINAL TOKENS] ключ=#{assigned_key} | статус={status_raw} | "
            f"зашло(in)={usage['input']} (кэш={usage['cached']}, новых={new_in}) | "
            f"вышло(out)={usage['output']} | всего(total)={usage['total']}"
        )

        budget.update(getattr(interaction, "usage", None) or getattr(event_interaction, "usage", None), None)
        if not budget.exceeded and budget.cumulative > budget.limit:
            budget.exceeded = True
            logger.error(
                f"🛑 [AG HARD LIMIT] Запуск {new_interaction_id} превысил лимит {budget.limit} ток. "
                f"(потрачено {budget.cumulative}) — по шагам usage не приходил, вовремя остановить не удалось."
            )
        if budget.cumulative <= 0:
            logger.warning(
                "⚠️ [AG HARD LIMIT] API не сообщил расход токенов — жёсткий лимит проверить не удалось."
            )

        key_pool.mark_ag_used(assigned_key)
        ag_cooldown_applied = True

        if budget.exceeded:
            logger.error(
                f"🛑 [AG HARD LIMIT] Запуск остановлен по жёсткому лимиту {budget.limit} ток. "
                f"| потрачено {budget.cumulative} ток."
            )
        elif "cancel" in status_raw:
            raise RuntimeError("Google прервал выполнение задачи в песочнице (status=cancelled).")

        if "fail" in status_raw:
            err_obj = str(getattr(interaction, "error", None) or getattr(event_interaction, "error", "Unknown error"))
            raise Exception(f"Задача Antigravity завершилась ошибкой: {err_obj}")

        raw_text = _extract_text_any(interaction, streamed_fallback=streamed_text)
        if not raw_text.strip() and event_interaction is not None:
            raw_text = _extract_text_any(event_interaction, streamed_fallback=streamed_text)

        if not raw_text.strip() or usage["total"] == 0:
            steps_cnt = len(getattr(interaction, "steps", None) or [])
            outs_cnt = len(getattr(interaction, "outputs", None) or [])
            logger.warning(
                f"🔍 [AG DIAGNOSTIC] status={status_raw} | steps={steps_cnt} | outputs={outs_cnt} | "
                f"raw_text_len={len(raw_text)} | streamed_len={len(streamed_text)} | "
                f"repr={repr(interaction)[:600]}"
            )

        output_text, sync_matches = _extract_and_normalize_sync_tags(raw_text)

        async def _try_download_from_env(path_to_get: str):
            for retry in range(2):
                try:
                    dl_client = create_genai_client(api_keys, assigned_key, timeout=60000, with_retry_opt=False)
                    file_data = await asyncio.wait_for(
                        run_in_ai_executor(dl_client.environments.files.download, environment=env_id, path=path_to_get),
                        timeout=60.0
                    )
                    content = file_data.read() if hasattr(file_data, "read") else file_data
                    if hasattr(content, "content"):
                        content = content.content
                    return content
                except Exception as dl_err:
                    err_txt = str(dl_err).lower()
                    if "404" in err_txt or "not_found" in err_txt or "not found" in err_txt:
                        return None
                    logger.warning(f"⚠️ [SYNC RETRY {retry+1}/2] '{path_to_get}': {type(dl_err).__name__}: {dl_err}")
                    await asyncio.sleep(1.5)
            return None

        file_urls = {}

        if not sync_matches and env_id and selected_files:
            try:
                env_files = await list_environment_files(api_keys, env_id, key_index=assigned_key)
                logger.info(f"🔍 [ENV AUTO-CHECK] Найдено файлов в песочнице: {[ef.get('path') for ef in env_files]}")
                selected_norm = {
                    re.sub(r"^(\./)+", "", f.strip().replace("\\", "/")).lstrip("/")
                    for f in selected_files if f and f.strip()
                }
                selected_names = {os.path.basename(s) for s in selected_norm}
                allow_basename = any("/" not in s for s in selected_norm)
                save_dir = os.path.abspath(os.path.join('/opt/friday/storage/uploads', os.path.basename(chat_uid or 'common')))
                os.makedirs(save_dir, exist_ok=True)

                for ef in env_files:
                    raw_ep = str(ef.get("path") or "")
                    ep = re.sub(r"^(\./)+", "", raw_ep.lstrip("/"))
                    if ep.startswith("workspace/"):
                        ep = ep[len("workspace/"):]
                    if ep in selected_norm or (allow_basename and os.path.basename(ep) in selected_names):
                        content = await _try_download_from_env(raw_ep)
                        if content is None:
                            continue
                        new_hash = hashlib.sha256(content).hexdigest()
                        old_hash = _local_manifest_sha256(file_manifest, ep)
                        if old_hash is not None and new_hash == old_hash:
                            logger.info(f"ℹ️ [ENV AUTO-CHECK] '{ep}' в песочнице не изменился (sha256 совпал), пропускаю.")
                            continue
                        clean_path = _sanitize_sync_path(ep)
                        if not clean_path:
                            continue
                        local_server_path = os.path.abspath(os.path.join(save_dir, clean_path))
                        if not local_server_path.startswith(save_dir + os.sep):
                            continue
                        os.makedirs(os.path.dirname(local_server_path), exist_ok=True)
                        with open(local_server_path, 'wb') as sf:
                            sf.write(content)
                        file_url = f"https://friday-assistant.ru/uploads/{os.path.basename(chat_uid or 'common')}/{urllib.parse.quote(clean_path)}?v={int(time.time())}"
                        file_urls[clean_path] = file_url
                        sync_matches.append(clean_path)
                        output_text = (output_text.rstrip() + f"\n[SYNC: {clean_path}]").strip()
                        logger.info(f"🛟 [ENV AUTO-SYNC] Восстановлен изменённый файл '{clean_path}' ({len(content)} Б)")
            except Exception as auto_e:
                logger.warning(f"⚠️ [ENV AUTO-SYNC ERR] {auto_e}")

        elif sync_matches and env_id:
            logger.info(f"📦 [SYNC LIST] Запрошена синхронизация: {sync_matches}")
            save_dir = os.path.abspath(os.path.join('/opt/friday/storage/uploads', os.path.basename(chat_uid or 'common')))
            os.makedirs(save_dir, exist_ok=True)
            env_client = create_genai_client(api_keys, assigned_key, timeout=180000)

            real_paths_in_env = None
            for sync_path in sync_matches:
                clean_path = _sanitize_sync_path(sync_path)
                if not clean_path:
                    continue

                local_server_path = os.path.abspath(os.path.join(save_dir, clean_path))
                if not local_server_path.startswith(save_dir + os.sep) or os.path.isdir(local_server_path):
                    continue

                fname = os.path.basename(clean_path)
                download_success = False

                for cp in [f"workspace/{clean_path}", clean_path]:
                    content = await _try_download_from_env(cp)
                    if content is not None:
                        os.makedirs(os.path.dirname(local_server_path), exist_ok=True)
                        with open(local_server_path, 'wb') as sf:
                            sf.write(content)
                        file_url = f"https://friday-assistant.ru/uploads/{os.path.basename(chat_uid or 'common')}/{urllib.parse.quote(clean_path)}?v={int(time.time())}"
                        file_urls[clean_path] = file_url
                        download_success = True
                        break

                if download_success:
                    continue

                if real_paths_in_env is None:
                    real_paths_in_env = []
                    try:
                        top_resp = await asyncio.wait_for(
                            run_in_ai_executor(env_client.environments.files.list, environment=env_id, path="", recursive=False),
                            timeout=30.0
                        )
                        for top_f in getattr(top_resp, "files", []) or []:
                            tname = (getattr(top_f, "name", "") or "").strip("/")
                            ttype = str(getattr(top_f, "type", "")).lower()
                            if not tname or tname in SYS_DIRS or tname.startswith("."):
                                continue
                            if "dir" not in ttype:
                                real_paths_in_env.append(getattr(top_f, "path", None) or tname)
                            else:
                                try:
                                    sub_resp = await asyncio.wait_for(
                                        run_in_ai_executor(env_client.environments.files.list, environment=env_id, path=tname, recursive=True),
                                        timeout=30.0
                                    )
                                    for sf_item in getattr(sub_resp, "files", []) or []:
                                        if "dir" in str(getattr(sf_item, "type", "")).lower():
                                            continue
                                        spath = getattr(sf_item, "path", None) or getattr(sf_item, "name", "")
                                        if spath and "__pycache__" not in spath:
                                            real_paths_in_env.append(spath)
                                except Exception:
                                    continue
                    except Exception as le:
                        logger.warning(f"⚠️ [ENV FILES] Ошибка поиска: {le}")

                for rp in real_paths_in_env:
                    norm_rp = rp.lstrip("/")
                    if norm_rp == clean_path or norm_rp.endswith("/" + clean_path) or ("/" not in clean_path and os.path.basename(norm_rp) == fname):
                        content = await _try_download_from_env(rp)
                        if content is not None:
                            os.makedirs(os.path.dirname(local_server_path), exist_ok=True)
                            with open(local_server_path, 'wb') as sf:
                                sf.write(content)
                            file_url = f"https://friday-assistant.ru/uploads/{os.path.basename(chat_uid or 'common')}/{urllib.parse.quote(clean_path)}?v={int(time.time())}"
                            file_urls[clean_path] = file_url
                            break

        if budget.exceeded:
            if output_text.strip():
                output_text += (
                    f"\n\n[Остановлен по жёсткому лимиту {budget.limit} токенов — "
                    f"часть работы сохранена.]"
                )
            else:
                raise BudgetExhaustedError(
                    f"Запуск остановлен по жёсткому лимиту {budget.limit} токенов "
                    f"(потрачено {budget.cumulative}) до выдачи ответа."
                )
        elif "incomplete" in status_raw:
            if output_text.strip():
                output_text += f"\n\n[Достигнут лимит {safe_api_max_tokens} некэшированных токенов — часть работы сохранена.]"
            else:
                raise BudgetExhaustedError(
                    f"Агент упёрся в лимит {safe_api_max_tokens} некэшированных токенов до выдачи ответа."
                )
        elif not output_text.strip() and not file_urls:
            raise RuntimeError(
                f"Песочница Antigravity ({ag_model}) завершилась со статусом '{status_raw}', "
                f"но вернула пустой ответ и не изменила ни одного файла (tokens={usage['total']}). "
                f"Попробуйте другую модель для antigravity_model в /admin/models (например, gemini-3.6-flash)."
            )

        return {
            "text": output_text,
            "files": {},
            "file_urls": file_urls,
            "environment_id": env_id,
            "interaction_id": None,
            "assigned_key": assigned_key,
            "usage": usage,
        }

    except asyncio.CancelledError:
        if new_interaction_id:
            await _cancel_interaction_safe(api_keys, assigned_key, new_interaction_id)
        raise
    except TimeoutError as te:
        logger.warning(f"⏰ [ТАЙМАУТ] Ключ #{assigned_key} ({ag_model}): {te}")
        if new_interaction_id:
            await _cancel_interaction_safe(api_keys, assigned_key, new_interaction_id)
        raise
    except Exception as e:
        key_errored = bool(key_pool.register_key_error(assigned_key, model=model_tag, exc=e))
        raise
    finally:
        if reserved and not ag_cooldown_applied and not key_errored:
            key_pool.mark_ag_used(assigned_key)


async def list_environment_files(api_keys: list[str], env_id: str, key_index: int = 0):
    client = create_genai_client(api_keys, key_index or 0, timeout=30000)
    items = []
    top_resp = await asyncio.wait_for(
        run_in_ai_executor(client.environments.files.list, environment=env_id, path="", recursive=False),
        timeout=30.0
    )
    for top_f in getattr(top_resp, "files", []) or []:
        tname = (getattr(top_f, "name", "") or "").strip("/")
        ttype = str(getattr(top_f, "type", "")).lower()
        if not tname or tname in SYS_DIRS or tname.startswith("."):
            continue
        if "dir" not in ttype:
            spath = getattr(top_f, "path", None) or tname
            items.append({"path": spath, "name": os.path.basename(spath), "size": int(getattr(top_f, "size_bytes", 0) or 0)})
        else:
            try:
                sub_resp = await asyncio.wait_for(
                    run_in_ai_executor(client.environments.files.list, environment=env_id, path=tname, recursive=True),
                    timeout=30.0
                )
            except Exception as se:
                logger.warning(f"⚠️ [ENV LIST SUBDIR] '{tname}': {se}")
                continue
            for sf_item in getattr(sub_resp, "files", []) or []:
                if "dir" in str(getattr(sf_item, "type", "")).lower():
                    continue
                spath = getattr(sf_item, "path", None) or getattr(sf_item, "name", "")
                if not spath or "__pycache__" in spath:
                    continue
                items.append({"path": spath, "name": os.path.basename(spath), "size": int(getattr(sf_item, "size_bytes", 0) or 0)})
    items.sort(key=lambda x: x["path"])
    return items


async def download_environment_file(api_keys: list[str], env_id: str, remote_path: str, chat_uid: str, key_index: int = 0):
    dl_client = create_genai_client(api_keys, key_index or 0, timeout=60000, with_retry_opt=False)
    file_data = await asyncio.wait_for(
        run_in_ai_executor(dl_client.environments.files.download, environment=env_id, path=remote_path),
        timeout=60.0
    )
    content = file_data.read() if hasattr(file_data, "read") else file_data
    if hasattr(content, "content"):
        content = content.content

    clean_rel = remote_path.strip().replace("\\", "/").lstrip("/")
    if clean_rel.startswith("workspace/"):
        clean_rel = clean_rel[len("workspace/"):]
    clean_rel = os.path.normpath(clean_rel).replace("\\", "/").lstrip("./")
    if clean_rel.startswith(".."):
        clean_rel = os.path.basename(clean_rel)

    safe_uid = os.path.basename(chat_uid or 'common')
    save_dir = os.path.abspath(os.path.join('/opt/friday/storage/uploads', safe_uid))
    local_server_path = os.path.abspath(os.path.join(save_dir, clean_rel))
    if not local_server_path.startswith(save_dir + os.sep):
        raise ValueError("Invalid file path")
    os.makedirs(os.path.dirname(local_server_path), exist_ok=True)
    with open(local_server_path, 'wb') as sf:
        sf.write(content)

    file_url = f"https://friday-assistant.ru/uploads/{safe_uid}/{urllib.parse.quote(clean_rel)}?v={int(time.time())}"
    return {"path": clean_rel, "url": file_url, "size": len(content)}


async def upload_file_to_environment(api_keys: list[str], env_id: str, local_server_path: str, remote_path: str, key_index: int = 0):
    client = create_genai_client(api_keys, key_index or 0, timeout=180000)
    clean_remote = remote_path.strip().replace("\\", "/").lstrip("/")

    def _do_upload():
        with open(local_server_path, "rb") as f:
            return client.environments.files.upload(
                environment=env_id,
                path=clean_remote,
                file=f,
                overwrite=True
            )

    await asyncio.wait_for(run_in_ai_executor(_do_upload), timeout=180.0)
    return clean_remote