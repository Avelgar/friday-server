# -*- coding: utf-8 -*-
import os
import re
import json
import struct
import zipfile
import asyncio
import logging
import mimetypes
import urllib.parse
import xml.etree.ElementTree as ET
from google.genai import types
from .key_pool import (
    GeminiKeyPool,
    _extract_status_code,
    classify_key_error,
    create_genai_client,
    is_transient_error,
    run_generate_content_in_thread,
)
from .model_config import get_models_config, to_api_model
from .prompts import DIRECT_SYSTEM_INSTRUCTION, PLANNER_SYSTEM_INSTRUCTION

logger = logging.getLogger("AI_Service")

DIRECT_HISTORY_CHAR_BUDGET = 12000
ANTIGRAVITY_HISTORY_CHAR_BUDGET = 5000
PLANNER_FILES_CHAR_BUDGET = 200_000
PLANNER_RETRY_CHAR_BUDGET = 60_000
PLANNER_WAIT_TIMEOUT_SEC = max(15.0, float(os.environ.get("PLANNER_TIMEOUT_SEC", 50.0) or 50.0))
PLANNER_HTTP_TIMEOUT_MS = int(max(10_000, (PLANNER_WAIT_TIMEOUT_SEC - 5.0) * 1000))
PLANNER_ATTEMPTS = 4
PLANNER_RETRY_DELAYS = (1.5, 2.0, 3.0)
PLANNER_FALLBACK_MODELS = [
    m.strip()
    for m in os.environ.get(
        "PLANNER_FALLBACK_MODELS",
        "gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite",
    ).split(",")
    if m.strip()
]
UPLOADS_DIR = "/opt/friday/storage/uploads"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
CALL_PREFIXES = ("[CALL_PLANNER", "[CALL_ANTIGRAVITY", "[ESCALATE_ANTIGRAVITY")
DECIDE_PREFIXES = CALL_PREFIXES + ("[GET_FILES", "[GET_TREE", "[DELETE:")
CMD_PREFIXES = ("[RUN_COMMAND", "CMD.EXE", "POWERSHELL", "CHCP ", "```CMD", "```POWERSHELL")
_ASK_USER_TAG_RE = re.compile(r"\[ASK_USER:[^\]]*\]", re.IGNORECASE)


def _is_model_unavailable_error(exc) -> bool:
    status = _extract_status_code(exc)
    if status == 404:
        return True
    low = str(exc or "").lower()
    return ("not found" in low or "not supported" in low) and "model" in low


def _compress_history_entries(
    recent_history: list | None,
    char_budget: int,
    max_items: int = 12,
    user_agent_cap: int = 1800,
    latest_tool_cap: int = 3000,
    old_tool_cap: int = 450,
) -> list[tuple[str, str]]:
    if not recent_history:
        return []

    tail = recent_history[-max_items:]
    collected: list[tuple[str, str]] = []
    used_chars = 0
    seen_latest_tool = False
    seen_pairs: set[tuple[str, str]] = set()

    for m in reversed(tail):
        r = m.get("role") or "user"
        txt = (m.get("text") or "").strip()
        if r == "agent":
            txt = _ASK_USER_TAG_RE.sub("", txt).strip()
        if not txt:
            continue

        # Убираем дублирующиеся сообщения пользователя/инструмента, засоряющие контекст
        dedup_key = (r, txt)
        if dedup_key in seen_pairs:
            continue
        seen_pairs.add(dedup_key)

        if r in ("tool", "system"):
            cap = old_tool_cap if seen_latest_tool else latest_tool_cap
            seen_latest_tool = True
        else:
            cap = user_agent_cap

        if len(txt) > cap:
            txt = txt[:cap] + "\n...[обрезано]..."

        if used_chars + len(txt) > char_budget and collected:
            break

        collected.append((r, txt))
        used_chars += len(txt)

    collected.reverse()
    return collected


def format_manifest_block(
    file_manifest: list | None,
    selected_files: list | None = None,
    with_urls: bool = True,
) -> str:
    if not file_manifest:
        return "Файлов на сервере пока нет."

    selected_norm = {
        re.sub(r"^(\./)+", "", f.strip().replace("\\", "/")).lstrip("/")
        for f in (selected_files or [])
        if f and f.strip()
    }

    ordered = list(file_manifest)
    if selected_norm:
        priority = [f for f in ordered if f["path"] in selected_norm]
        others = [f for f in ordered if f["path"] not in selected_norm]
        ordered = priority + others[:6]
    else:
        ordered = ordered[:50]

    lines = []
    for f in ordered:
        size_kb = f["size"] / 1024.0
        size_str = f"{size_kb:.1f} КБ" if size_kb >= 0.1 else f"{f['size']} Б"
        lines_info = f", ~{f['lines']} строк" if f.get("lines") is not None else ""
        mark = " [ЦЕЛЕВОЙ ФАЙЛ]" if f["path"] in selected_norm else ""
        if with_urls:
            lines.append(f"• {f['path']}{mark} ({size_str}{lines_info}) | curl: {f['url']}")
        else:
            lines.append(f"• {f['path']}{mark} ({size_str}{lines_info})")
    return "\n".join(lines)


def format_stateless_prompt_parts(
    prompt_text: str,
    recent_history: list = None,
    project_tree: str = None,
    file_manifest: list = None,
    selected_files: list = None,
    embedded_files_block: str = "",
) -> dict:
    tree_block = ""
    if project_tree and project_tree.strip():
        tree_txt = project_tree.strip()
        if len(tree_txt) > 4000:
            tree_txt = tree_txt[:4000] + "\n...[дерево обрезано]..."
        tree_block = f"# Дерево проекта:\n{tree_txt}"

    manifest_txt = format_manifest_block(file_manifest, selected_files=selected_files, with_urls=True)
    manifest_block = f"# Файлы на сервере:\n{manifest_txt}"

    history_block = ""
    entries = _compress_history_entries(recent_history, char_budget=ANTIGRAVITY_HISTORY_CHAR_BUDGET, max_items=6)
    if entries:
        lines = []
        for r, txt in entries:
            label = "Пользователь" if r == "user" else ("IDE" if r in ("system", "tool") else "Ассистент")
            lines.append(f"[{label}]: {txt}")
        history_block = "# Недавний контекст:\n" + "\n\n".join(lines)

    files_block = embedded_files_block.strip() if embedded_files_block else ""
    task_block = f"# Задача этого шага:\n{prompt_text}"

    sections = [b for b in (tree_block, manifest_block, files_block, history_block, task_block) if b]
    return {
        "full_text": "\n\n".join(sections),
        "tree": tree_block,
        "manifest": manifest_block,
        "files": files_block,
        "history": history_block,
        "task": task_block,
    }


def _resolve_disk_path(f: dict) -> str | None:
    dp = f.get("disk_path")
    if dp and os.path.isfile(dp):
        return dp
    url = f.get("url") or ""
    m = re.search(r"/uploads/([^/]+)/([^?]+)", url)
    if m:
        c_uid = os.path.basename(urllib.parse.unquote(m.group(1)))
        rel = urllib.parse.unquote(m.group(2)).lstrip("/")
        base = os.path.abspath(os.path.join(UPLOADS_DIR, c_uid))
        cand = os.path.abspath(os.path.join(base, rel))
        if cand.startswith(base + os.sep) and os.path.isfile(cand):
            return cand
    return None


def _summarize_stl(disk_path: str, rel_path: str) -> str:
    size = os.path.getsize(disk_path)
    with open(disk_path, "rb") as f:
        header = f.read(84)
        if len(header) == 84:
            tri_count = struct.unpack("<I", header[80:84])[0]
            if tri_count > 0 and (84 + tri_count * 50) == size:
                min_x = min_y = min_z = float("inf")
                max_x = max_y = max_z = float("-inf")
                for _ in range(min(tri_count, 500_000)):
                    rec = f.read(50)
                    if len(rec) < 50:
                        break
                    vals = struct.unpack("<12fH", rec)
                    for vi in (3, 6, 9):
                        x, y, z = vals[vi], vals[vi + 1], vals[vi + 2]
                        if x < min_x: min_x = x
                        if x > max_x: max_x = x
                        if y < min_y: min_y = y
                        if y > max_y: max_y = y
                        if z < min_z: min_z = z
                        if z > max_z: max_z = z
                return (
                    f"[Binary STL: {rel_path} | размер={size} байт | треугольников={tri_count}]\n"
                    f"Габариты (Bounding Box):\n"
                    f"  X: [{min_x:.3f} .. {max_x:.3f}] (размер {max_x - min_x:.3f})\n"
                    f"  Y: [{min_y:.3f} .. {max_y:.3f}] (размер {max_y - min_y:.3f})\n"
                    f"  Z: [{min_z:.3f} .. {max_z:.3f}] (размер {max_z - min_z:.3f})"
                )

    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    tri_count = 0
    with open(disk_path, "r", encoding="utf-8", errors="replace") as tf:
        for line in tf:
            s = line.strip()
            if s.startswith("facet normal"):
                tri_count += 1
            elif s.startswith("vertex "):
                parts = s.split()
                if len(parts) >= 4:
                    try:
                        x, y, z = float(parts[1]), float(parts[2]), float(parts[3])
                        if x < min_x: min_x = x
                        if x > max_x: max_x = x
                        if y < min_y: min_y = y
                        if y > max_y: max_y = y
                        if z < min_z: min_z = z
                        if z > max_z: max_z = z
                    except ValueError:
                        pass
    if tri_count > 0 and min_x != float("inf"):
        return (
            f"[ASCII STL: {rel_path} | размер={size} байт | треугольников={tri_count}]\n"
            f"Габариты (Bounding Box):\n"
            f"  X: [{min_x:.3f} .. {max_x:.3f}] (размер {max_x - min_x:.3f})\n"
            f"  Y: [{min_y:.3f} .. {max_y:.3f}] (размер {max_y - min_y:.3f})\n"
            f"  Z: [{min_z:.3f} .. {max_z:.3f}] (размер {max_z - min_z:.3f})"
        )
    return f"[STL файл {rel_path}, {size} байт]"


def _read_numbered_file_content(disk_path: str, rel_path: str) -> str | None:
    if not disk_path or not os.path.isfile(disk_path):
        return None
    ext = os.path.splitext(rel_path)[1].lower()
    try:
        if ext == ".stl":
            return _summarize_stl(disk_path, rel_path)
        if ext == ".docx":
            with zipfile.ZipFile(disk_path, "r") as z:
                xml_bytes = z.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            lines = ["".join(p.itertext()) for p in root.iter() if p.tag.endswith("}p")]
        else:
            with open(disk_path, "rb") as f:
                raw = f.read()
            if b"\x00" in raw[:4096]:
                return f"[Бинарный файл {rel_path}, {len(raw)} байт]"
            lines = raw.decode("utf-8", errors="replace").splitlines()
        return "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, start=1))
    except Exception as e:
        return f"[Не удалось прочитать {rel_path}: {e}]"


def build_direct_contents(prompt_text: str, recent_history: list = None) -> list[types.Content]:
    turns: list[tuple[str, str]] = []
    entries = _compress_history_entries(recent_history, char_budget=DIRECT_HISTORY_CHAR_BUDGET)

    for r, txt in entries:
        if r == "agent":
            role = "model"
        elif r in ("tool", "system"):
            role = "user"
            txt = f"[Событие IDE]: {txt}"
        else:
            role = "user"

        if turns and turns[-1][0] == role:
            turns[-1] = (role, turns[-1][1] + "\n\n" + txt)
        else:
            turns.append((role, txt))

    while turns and turns[0][0] == "model":
        turns.pop(0)

    if turns and turns[-1][0] == "user":
        turns[-1] = ("user", turns[-1][1] + "\n\n" + prompt_text)
    else:
        turns.append(("user", prompt_text))

    return [
        types.Content(role=role, parts=[types.Part.from_text(text=text)])
        for role, text in turns
    ]


_SYNC_TAG_RE = re.compile(r"\[SYNC:\s*([^\]]+)\]", re.IGNORECASE)

_FILLER_PREFIX_RE = re.compile(
    r"^[^\[]{0,120}?[:\-—]\s*(?=\[(?:CALL_|ESCALATE_|GET_FILES|GET_TREE|SYNC:))",
    re.DOTALL,
)


def _norm_tag_start(text: str) -> str:
    t = (text or "").lstrip()
    if t.startswith("["):
        return t
    m = _FILLER_PREFIX_RE.match(t)
    return t[m.end():] if m else t


class EmptyPlanError(RuntimeError):
    """Планировщик вернул пустой план: steps=[], need_files=[], summary=""."""


class PlannerFailedError(EmptyPlanError):
    def __init__(
        self,
        message: str,
        raw_text: str = "",
        out_tokens: int = 0,
        reason: str = "empty",
        asked_files: list | None = None,
    ):
        super().__init__(message)
        self.raw_text = raw_text or ""
        self.out_tokens = int(out_tokens or 0)
        self.reason = reason or "empty"
        self.asked_files = list(asked_files or [])


_FILLER_REPLY_RE = re.compile(
    r"^(?:готово|план отменён|отменено|ок|ok|принято|сделано|done)\.?$",
    re.IGNORECASE,
)


def _is_filler_reply(role, text: str) -> bool:
    if not role or role in ("tool", "system"):
        return False
    return bool(_FILLER_REPLY_RE.match((text or "").strip()))


def is_empty_plan(plan) -> bool:
    if not isinstance(plan, dict):
        return True
    need = [n for n in (plan.get("need_files") or []) if str(n).strip()]
    steps = plan.get("steps") or []
    summary = (plan.get("summary") or "").strip()
    return not need and not steps and not summary


_FILLER_SUMMARY_RE = re.compile(
    r"^(?:готово|сделано|выполнено|план отменён|отменено|ок|ok|принято|done)[.!]?$",
    re.IGNORECASE,
)


def summarize_planner_failure(
    raw_text: str,
    out_tokens: int = 0,
    reason: str = "",
    asked_files: list | None = None,
) -> str:
    asked = [a for a in (asked_files or []) if a]
    if reason == "asked_present_files" and asked:
        return (
            f"⚠️ Планировщик зациклился: он снова просит файлы, которые уже есть "
            f"на сервере ({', '.join(asked[:5])}).\n\n"
            "Скорее всего файл слишком большой и попал в промпт обрезанным. "
            "Попробуй сузить задачу: назови один файл и конкретное место "
            "(например «в js/world.js функция drawDistrict»)."
        )

    raw = (raw_text or "").strip()
    snippet = re.sub(r"\s+", " ", raw)[:300]
    if not raw:
        return (
            "⚠️ Планировщик вернул ПУСТОЙ ответ"
            + (f" ({out_tokens} ток. на выходе)" if out_tokens else "")
            + " — модель не написала ничего.\n\n"
            "Файлы на сервер пришли, дело не в них: ключ или модель отдали пустой "
            "ответ. Повтори задачу — на другой попытке обычно проходит."
        )

    if reason == "filler":
        return (
            f"⚠️ Вместо плана планировщик прислал отписку: «{snippet[:120]}».\n\n"
            "Работы в ней нет. Повтори задачу или уточни: какой файл менять "
            "и что именно в нём сделать."
        )

    return (
        f"⚠️ Планировщик выдал не план, а «{snippet}».\n\n"
        "Это не по делу. Повтори задачу или уточни её: какой файл менять "
        "и что именно в нём сделать."
    )


_RUN_COMMAND_RE = re.compile(r"\[RUN_COMMAND[^\]]*\]", re.IGNORECASE)
_CMD_FENCE_RE = re.compile(
    r"```(?:cmd|powershell|powershell5|bat|shell|sh|bash|console|terminal)\b[^\n]*\n.*?(?:```|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_CMD_LINE_RE = re.compile(
    r"(?im)^\s*(?:\$\s*)?(?:cmd(?:\.exe)?\s+/|powershell(?:\.exe)?\s|chcp\s|curl\s|wget\s|npm\s+(?:i|install|run)|pip\s+install|git\s+(?:clone|pull|push)|python\s+-m\s+pip)\S*.*$"
)


def _strip_run_command(text: str) -> tuple[str, list[str]]:
    if not text:
        return text, []

    found: list[str] = []

    def _grab(m):
        body = m.group(1).strip() if m.groups() else m.group(0).strip()
        if body and body not in found:
            found.append(body)
        return ""

    cleaned = re.sub(r"\[RUN_COMMAND:\s*([^\]]*)\]", _grab, text, flags=re.IGNORECASE)
    cleaned = _RUN_COMMAND_RE.sub("", cleaned)
    cleaned = _CMD_FENCE_RE.sub("", cleaned)

    kept_lines = []
    for line in cleaned.splitlines():
        if _CMD_LINE_RE.match(line):
            cmd = line.strip()
            if cmd and cmd not in found:
                found.append(cmd)
            continue
        kept_lines.append(line)

    cleaned = "\n".join(kept_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, found


_FILE_MENTION_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+\.(?:js|mjs|cjs|ts|tsx|jsx|json|css|scss|html|py|lua|glsl|vert|frag|md|txt|yml|yaml|xml|java|c|cpp|h|cs|go|rs|rb|php|sql))\b",
    re.IGNORECASE,
)


def extract_mentioned_files(text: str, project_tree: str | None = None) -> list[str]:
    if not text:
        return []
    tree = project_tree or ""
    found: list[str] = []
    for m in _FILE_MENTION_RE.finditer(text):
        path = re.sub(r"^(\./)+", "", m.group(1).replace("\\", "/")).lstrip("/")
        if not path or path in found:
            continue
        if tree and os.path.basename(path) not in tree and path not in tree:
            continue
        found.append(path)
    return found


def _sync_paths_exist(files: list[str], file_manifest: list | None) -> bool:
    if not files or not file_manifest:
        return False
    known = {f["path"] for f in file_manifest}
    return all(f in known for f in files)


def _inject_sync_tag(text: str, files: list[str]) -> str:
    missing = [f for f in files if not re.search(rf"\[SYNC:\s*{re.escape(f)}\s*\]", text, re.IGNORECASE)]
    if not missing:
        return text
    block = "\n".join(f"[SYNC: {p}]" for p in missing)
    return f"{block}\n\n{text}".strip()


_CODE_FENCE_RE = re.compile(r"```([^\s`]*)[ \t]*\n(.*?)(?:```|\Z)", re.DOTALL)
_FULL_REWRITE_MIN_LINES = 40


def _find_manifest_entry(rel_path: str, file_manifest: list | None) -> dict | None:
    for f in (file_manifest or []):
        if f.get("path") == rel_path:
            return f
    return None


def _apply_code_patch(text: str, rel_path: str, file_manifest: list | None = None) -> str | None:
    blocks = [(m.group(1) or "", m.group(2)) for m in _CODE_FENCE_RE.finditer(text or "")]
    if not blocks:
        return None

    entry = _find_manifest_entry(rel_path, file_manifest)
    disk_p = _resolve_disk_path(entry) if entry else None
    if not disk_p:
        return None
    try:
        with open(disk_p, "r", encoding="utf-8", errors="replace") as fh:
            current = fh.read()
    except Exception:
        return None

    current_lines = current.splitlines()
    fname = os.path.basename(rel_path)

    def _named(lang: str) -> bool:
        lang_l = (lang or "").strip().lower()
        return bool(lang_l) and (rel_path.lower() in lang_l or fname.lower() in lang_l)

    ordered = [b for b in blocks if _named(b[0])] + [b for b in blocks if not _named(b[0])]
    for _lang, body in ordered:
        raw_lines = body.split("\n")
        segments: list[tuple[str, str]] = []
        for line in raw_lines:
            if line.startswith("+++") or line.startswith("---"):
                continue
            if line.startswith("+"):
                segments.append(("add", line[1:]))
            elif line.strip():
                segments.append(("ctx", line))
        added = [t for k, t in segments if k == "add"]
        anchors = [t for k, t in segments if k == "ctx"]
        if not added or not anchors:
            continue

        match_at = None
        for i in range(len(current_lines) - len(anchors) + 1):
            if all(current_lines[i + j].rstrip() == anchors[j].rstrip() for j in range(len(anchors))):
                match_at = i
                break
        if match_at is None:
            continue

        replacement: list[str] = []
        file_i = match_at
        for kind, line_text in segments:
            if kind == "ctx":
                replacement.append(current_lines[file_i])
                file_i += 1
            else:
                replacement.append(line_text)
        new_lines = current_lines[:match_at] + replacement + current_lines[file_i:]
        return "\n".join(new_lines) + ("\n" if current.endswith("\n") else "")

    for lang, body in blocks:
        if _named(lang):
            return body if body.endswith("\n") else body + "\n"

    big = [b for _l, b in blocks if len(b.splitlines()) >= _FULL_REWRITE_MIN_LINES]
    if len(big) == 1:
        body = big[0]
        return body if body.endswith("\n") else body + "\n"

    return None


def parse_direct_edit(text: str, file_manifest: list | None = None) -> dict | None:
    s = (text or "").strip()
    if not s or "```" not in s:
        return None
    sync_files = [m.group(1).strip() for m in _SYNC_TAG_RE.finditer(s)]
    if not sync_files:
        return None
    sync_files = [
        re.sub(r"^(\./)+", "", f.replace("\\", "/")).lstrip("/")
        for f in sync_files
    ]
    if not _sync_paths_exist(sync_files, file_manifest):
        return None
    return {"sync_files": sync_files}


def parse_antigravity_call(text: str) -> dict | None:
    s = (text or "").strip()
    if not s:
        return None

    if re.search(r"\[ESCALATE_ANTIGRAVITY\b", s, flags=re.IGNORECASE):
        return {"task": None, "files": [], "network": False}

    short_form = re.search(r"\[CALL_(?:PLANNER|ANTIGRAVITY)\s*\]", s, flags=re.IGNORECASE)
    if short_form:
        return {"task": None, "files": [], "network": False}

    task_m = re.search(r"\[CALL_(?:PLANNER|ANTIGRAVITY)\s*:\s*(.+?)\]", s, flags=re.DOTALL | re.IGNORECASE)
    if not task_m:
        return None

    body = task_m.group(1).strip()
    need_network = False
    files: list[str] = []

    net_m = re.search(r"\|\s*network\s*:\s*([^\|\]]+)", body, flags=re.IGNORECASE)
    if net_m:
        val = net_m.group(1).strip().lower()
        need_network = val in ("да", "yes", "true", "1", "enabled")
        body = body[:net_m.start()] + body[net_m.end():]

    files_m = re.search(r"\|\s*files\s*:\s*([^\|\]]+)", body, flags=re.IGNORECASE)
    if files_m:
        raw_files = files_m.group(1).strip()
        if raw_files.lower() not in ("нет", "none", "-", "пусто", ""):
            files = [
                re.sub(r"^(\./)+", "", f.strip().replace("\\", "/")).lstrip("/")
                for f in raw_files.split(",")
                if f.strip()
            ]
        body = body[:files_m.start()] + body[files_m.end():]

    task = body.strip(" |\n\t")
    return {"task": task or None, "files": files, "network": need_network}


def _could_be_call_tag(text_upper: str) -> bool:
    compact = "".join(text_upper.split())
    for p in DECIDE_PREFIXES + CMD_PREFIXES:
        if p.startswith(compact) or compact.startswith(p):
            return True
    return False


async def run_direct(
    key_pool: GeminiKeyPool,
    api_keys: list[str],
    prompt_text: str,
    recent_history: list = None,
    project_tree: str = None,
    file_manifest: list = None,
    status_callback=None,
    chunk_callback=None,
    assigned_key: int = None,
    per_request_key: bool = True,
    **kwargs,
):
    contents = build_direct_contents(prompt_text, recent_history=recent_history)

    context_sections = [DIRECT_SYSTEM_INSTRUCTION]
    if project_tree and project_tree.strip():
        tree_txt = project_tree.strip()
        if len(tree_txt) > 5000:
            tree_txt = tree_txt[:5000] + "\n...[дерево обрезано]..."
        context_sections.append(f"ДЕРЕВО ПРОЕКТА:\n{tree_txt}")
    else:
        context_sections.append("ДЕРЕВО ПРОЕКТА: отсутствует (при необходимости запроси [GET_TREE]).")

    manifest_txt = format_manifest_block(file_manifest, with_urls=False)
    context_sections.append(f"ФАЙЛЫ НА СЕРВЕРЕ:\n{manifest_txt}")
    full_system_instruction = "\n\n".join(context_sections)

    cfg = get_models_config()
    model_name = to_api_model(cfg["direct_model"])

    is_25 = "2.5" in model_name
    thinking_cfg = types.ThinkingConfig(thinking_budget=0) if is_25 else types.ThinkingConfig(thinking_level="low")
    afc_cfg = types.AutomaticFunctionCallingConfig(disable=True) if hasattr(types, "AutomaticFunctionCallingConfig") else None
    config_kwargs = {
        "system_instruction": full_system_instruction,
        "max_output_tokens": 8192,
        "thinking_config": thinking_cfg,
    }
    if afc_cfg is not None:
        config_kwargs["automatic_function_calling"] = afc_cfg
    config = types.GenerateContentConfig(**config_kwargs)

    if per_request_key:
        key_idx = key_pool.pick_key_for_request(model=model_name, avoid_index=assigned_key)
    elif assigned_key is not None and key_pool.is_usable(assigned_key, model=model_name):
        key_idx = assigned_key
    else:
        key_idx = key_pool.get_best_key(model=model_name)

    client = create_genai_client(api_keys, key_idx, timeout=25000)

    flushed_any = False
    early_buf = ""
    full_parts: list[str] = []
    usage_info = {"input": 0, "cached": 0, "output": 0, "total": 0}

    try:
        if status_callback:
            short_m = model_name.replace("models/", "")
            await status_callback({"status": f"Direct ({short_m}, ключ #{key_idx})..."})

        stream = await asyncio.wait_for(
            client.aio.models.generate_content_stream(
                model=model_name,
                contents=contents,
                config=config,
            ),
            timeout=20.0
        )

        async for chunk in stream:
            um = getattr(chunk, "usage_metadata", None)
            if um:
                usage_info = {
                    "input": int(getattr(um, "prompt_token_count", 0) or 0),
                    "cached": int(getattr(um, "cached_content_token_count", 0) or 0),
                    "output": int(getattr(um, "candidates_token_count", 0) or 0),
                    "total": int(getattr(um, "total_token_count", 0) or 0),
                }

            delta = ""
            try:
                delta = chunk.text or ""
            except Exception:
                delta = ""
            if not delta:
                continue

            full_parts.append(delta)

            if not flushed_any:
                early_buf += delta
                stripped_up = _norm_tag_start(early_buf).upper()
                if stripped_up and not stripped_up.startswith("["):
                    flushed_any = True
                    if chunk_callback:
                        await chunk_callback(early_buf)
                elif stripped_up and not _could_be_call_tag(stripped_up):
                    flushed_any = True
                    if chunk_callback:
                        await chunk_callback(early_buf)
            else:
                if chunk_callback:
                    await chunk_callback(delta)

        full_text = "".join(full_parts).strip()

        full_text, stripped_cmds = _strip_run_command(full_text)
        if stripped_cmds:
            logger.warning(
                f"🚫 [NO TERMINAL] DIRECT предложил {len(stripped_cmds)} команд(ы) — вырезано: "
                f"{str(stripped_cmds[0])[:120]}"
            )

        call_info = parse_antigravity_call(full_text)
        if call_info is not None:
            key_pool.mark_success(key_idx, model=model_name)
            logger.info(f"⚡ [DIRECT {model_name}] Ключ #{key_idx} | in={usage_info['input']} out={usage_info['output']} total={usage_info['total']} -> PLANNER")
            return {
                "escalate": True,
                "ag_task": call_info["task"],
                "ag_files": call_info["files"],
                "need_network": call_info["network"],
                "assigned_key": key_idx,
            }

        edit_info = parse_direct_edit(full_text, file_manifest)
        if edit_info:
            patched = {}
            applied = []
            for rel_p in edit_info["sync_files"]:
                new_src = _apply_code_patch(text=full_text, rel_path=rel_p, file_manifest=file_manifest)
                if new_src is not None:
                    patched[rel_p] = new_src
                    applied.append(rel_p)
            if applied:
                key_pool.mark_success(key_idx, model=model_name)
                logger.info(
                    f"🩹 [DIRECT EDIT] Ключ #{key_idx}: правка без песочницы -> {', '.join(applied)}"
                )
                return {
                    "escalate": False,
                    "text": full_text,
                    "file_urls": {},
                    "direct_edits": patched,
                    "assigned_key": key_idx,
                    "usage": usage_info,
                }

        if not flushed_any and early_buf and chunk_callback:
            await chunk_callback(early_buf)

        key_pool.mark_success(key_idx, model=model_name)
        logger.info(f"⚡ [DIRECT {model_name}] Ключ #{key_idx} | in={usage_info['input']} cached={usage_info['cached']} out={usage_info['output']} total={usage_info['total']}")

        return {
            "escalate": False,
            "text": full_text,
            "file_urls": {},
            "assigned_key": key_idx,
            "usage": usage_info,
        }

    except Exception as e:
        logger.warning(f"⚠️ [DIRECT {model_name}] Ошибка на ключе #{key_idx}: {e}")
        if flushed_any:
            return {
                "escalate": False,
                "text": "".join(full_parts).strip(),
                "file_urls": {},
                "assigned_key": key_idx,
                "usage": usage_info,
            }
        key_pool.register_key_error(key_idx, model=model_name, exc=e)
        raise
    finally:
        try:
            if hasattr(client, "aio") and hasattr(client.aio, "aclose"):
                await client.aio.aclose()
        except Exception:
            pass


async def run_planner(
    key_pool: GeminiKeyPool,
    api_keys: list[str],
    task_prompt: str,
    recent_history: list = None,
    project_tree: str = None,
    file_manifest: list = None,
    selected_files: list = None,
    status_callback=None,
    assigned_key: int = None,
    per_request_key: bool = True,
) -> dict:
    """Читает файлы (и скриншоты) с диска и строит пошаговый план. При 503/504 переключается на резервные модели."""
    cfg = get_models_config()
    primary_model = to_api_model(cfg["router_model"])
    model_chain = [primary_model]
    for fb in PLANNER_FALLBACK_MODELS:
        fb_api = to_api_model(fb)
        if fb_api not in model_chain:
            model_chain.append(fb_api)

    selected_norm = {
        re.sub(r"^(\./)+", "", f.strip().replace("\\", "/")).lstrip("/")
        for f in (selected_files or [])
        if f and f.strip()
    }

    ordered_files = list(file_manifest or [])
    if selected_norm:
        ordered_files.sort(key=lambda f: (0 if f["path"] in selected_norm else 1, -f.get("mtime", 0)))

    def _build_planner_messages(budget: int, shrink_images: bool = False) -> tuple[list, list]:
        blocks: list[str] = []
        imgs: list = []

        texts: list[tuple[str, str]] = []
        for f in ordered_files:
            disk_p = _resolve_disk_path(f)
            if not disk_p:
                continue

            ext = os.path.splitext(f["path"])[1].lower()
            if ext in IMAGE_EXTS:
                if not shrink_images and len(imgs) < 3 and os.path.getsize(disk_p) <= 10 * 1024 * 1024:
                    try:
                        with open(disk_p, "rb") as imgf:
                            img_bytes = imgf.read()
                        mime, _ = mimetypes.guess_type(disk_p)
                        imgs.append(types.Part.from_bytes(data=img_bytes, mime_type=mime or "image/png"))
                        blocks.append(f"=== ИЗОБРАЖЕНИЕ: {f['path']} (передано в запрос как картинка) ===")
                    except Exception:
                        pass
                continue

            numbered = _read_numbered_file_content(disk_p, f["path"])
            if not numbered:
                continue
            texts.append((f["path"], numbered))

        if not texts:
            return blocks, imgs

        per_file = max(budget // len(texts), 4_000)
        for path, numbered in texts:
            if len(numbered) > per_file:
                numbered = numbered[:per_file] + (
                    f"\n...[файл {path} обрезан: он больше лимита на файл "
                    f"({per_file} симв.) — дальше не читай, пиши план по началу]..."
                )
            blocks.append(f"=== ФАЙЛ: {path} ===\n{numbered}")

        return blocks, imgs

    def _render_planner_input(blocks: list[str]) -> str:
        parts = []
        if project_tree and project_tree.strip():
            parts.append(f"# Дерево проекта:\n{project_tree.strip()[:5000]}")
        if ordered_files:
            listed = ", ".join(f["path"] for f in ordered_files)
            parts.append(
                "# Файлы на сервере (ВСЕ они уже переданы ниже, запрашивать их снова НЕЛЬЗЯ):\n"
                f"{listed}"
            )
        if blocks:
            parts.append("# Содержимое файлов с сервера:\n\n" + "\n\n".join(blocks))
        elif not ordered_files:
            parts.append("# Файлы на сервере:\nФайлов на сервере нет.")

        clean_history = [
            m for m in (recent_history or [])
            if not _is_filler_reply(m.get("role"), m.get("text"))
        ]
        entries = _compress_history_entries(clean_history, char_budget=5000, max_items=6)
        if entries:
            h_lines = [f"[{'Пользователь' if r == 'user' else ('IDE' if r in ('tool', 'system') else 'Ассистент')}]: {t}" for r, t in entries]
            parts.append("# Недавний контекст:\n" + "\n\n".join(h_lines))

        parts.append(f"# Задача:\n{task_prompt}")
        return "\n\n".join(parts)

    def _make_gen_cfg(model_name: str) -> types.GenerateContentConfig:
        is_25 = "2.5" in model_name
        thinking_cfg = types.ThinkingConfig(thinking_budget=1024) if is_25 else types.ThinkingConfig(thinking_level="low")
        afc_cfg = types.AutomaticFunctionCallingConfig(disable=True) if hasattr(types, "AutomaticFunctionCallingConfig") else None
        cfg_kwargs = {
            "system_instruction": PLANNER_SYSTEM_INSTRUCTION,
            "max_output_tokens": 8192,
            "response_mime_type": "application/json",
            "thinking_config": thinking_cfg,
        }
        if afc_cfg is not None:
            cfg_kwargs["automatic_function_calling"] = afc_cfg
        return types.GenerateContentConfig(**cfg_kwargs)

    attempts = max(PLANNER_ATTEMPTS, len(model_chain))
    model_pos = 0
    key_idx = assigned_key
    last_err = None
    last_empty = None
    last_raw_text = ""
    last_out_tokens = 0
    have_paths = {f["path"] for f in (file_manifest or [])}
    have_names = {os.path.basename(p) for p in have_paths}
    requested_again = []
            for nf in (plan_data.get("need_files") or []):
                clean_nf = re.sub(r"^(\./)+", "", str(nf).strip().replace("\\", "/")).lstrip("/")
                # По basename сверяем только если путь указан без папки (без '/'),
                # иначе districts/desert/config.json ошибочно совпадает с districts/default/config.json
                if clean_nf in have_paths or ("/" not in clean_nf and clean_nf in have_names):
                    requested_again.append(clean_nf)

    for attempt in range(attempts):
        attempt_model = model_chain[min(model_pos, len(model_chain) - 1)]

        if attempt == 0 and not per_request_key and assigned_key is not None and key_pool.is_usable(assigned_key, model=attempt_model):
            key_idx = assigned_key
        else:
            key_idx = key_pool.pick_key_for_request(model=attempt_model, avoid_index=key_idx)

        if status_callback:
            short_m = attempt_model.replace("models/", "")
            if attempt == 0:
                await status_callback({"status": f"Планировщик ({short_m}) изучает файлы..."})
            else:
                await status_callback({"status": f"Планировщик ({short_m}, попытка {attempt + 1}/{attempts})..."})

        shrink = attempt > 0 and isinstance(last_err, (asyncio.TimeoutError, TimeoutError))
        files_budget = PLANNER_FILES_CHAR_BUDGET if not shrink else PLANNER_RETRY_CHAR_BUDGET
        file_blocks, image_parts = _build_planner_messages(files_budget, shrink_images=shrink)
        planner_input = _render_planner_input(file_blocks)
        if isinstance(last_err, EmptyPlanError):
            planner_input += (
                "\n\n# ВАЖНО:\n"
                "Предыдущий ответ был пустым планом (steps=[], need_files=[], summary=\"\").\n"
                "Все файлы с сервера уже переданы выше — повторно просить их нельзя.\n"
                "Либо составь steps с точными инструкциями, либо напиши содержательный summary."
            )
        contents = [types.Content(role="user", parts=[types.Part.from_text(text=planner_input), *image_parts])]
        gen_cfg = _make_gen_cfg(attempt_model)

        logger.info(
            f"🧠 [PLANNER {attempt_model}] попытка {attempt + 1}/{attempts} | Ключ #{key_idx} | "
            f"файлов={len(file_blocks)} | картинок={len(image_parts)} | символов входа={len(planner_input)}"
        )

        client = create_genai_client(api_keys, key_idx, timeout=PLANNER_HTTP_TIMEOUT_MS)
        try:
            resp = await run_generate_content_in_thread(
                client,
                timeout_sec=PLANNER_WAIT_TIMEOUT_SEC,
                model=attempt_model,
                contents=contents,
                config=gen_cfg,
            )
            key_pool.mark_success(key_idx, model=attempt_model)

            um = getattr(resp, "usage_metadata", None)
            u_in = int(getattr(um, "prompt_token_count", 0) or 0) if um else 0
            u_cac = int(getattr(um, "cached_content_token_count", 0) or 0) if um else 0
            u_out = int(getattr(um, "candidates_token_count", 0) or 0) if um else 0
            u_tot = int(getattr(um, "total_token_count", 0) or 0) if um else 0
            logger.info(f"📊 [PLANNER TOKENS] {attempt_model} | in={u_in} cached={u_cac} out={u_out} total={u_tot}")

            raw_json = (getattr(resp, "text", None) or "").strip()
            last_raw_text = raw_json
            last_out_tokens = u_out
            raw_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json, flags=re.IGNORECASE | re.DOTALL).strip()
            try:
                plan_data = json.loads(raw_json)
            except json.JSONDecodeError as je:
                raise PlannerFailedError(
                    f"Планировщик вернул не JSON ({je}), out={u_out} ток.: {raw_json[:200]!r}",
                    raw_text=raw_json,
                    out_tokens=u_out,
                    reason="bad_json",
                )
            if not isinstance(plan_data, dict):
                raise PlannerFailedError(
                    f"Планировщик вернул JSON не-объект, out={u_out} ток.: {str(plan_data)[:200]!r}",
                    raw_text=str(plan_data),
                    out_tokens=u_out,
                    reason="bad_json",
                )

            if is_empty_plan(plan_data):
                raise PlannerFailedError(
                    f"Пустой план (steps=0, need_files=0, summary пустой), out={u_out} ток.",
                    raw_text=raw_json,
                    out_tokens=u_out,
                    reason="empty",
                )

            requested_again = []
            for nf in (plan_data.get("need_files") or []):
                clean_nf = re.sub(r"^(\./)+", "", str(nf).strip().replace("\\", "/")).lstrip("/")
                if clean_nf in have_paths or os.path.basename(clean_nf) in have_names:
                    requested_again.append(clean_nf)
            if requested_again:
                raise PlannerFailedError(
                    f"Просит файлы, которые уже переданы: {', '.join(requested_again[:4])}, out={u_out} ток.",
                    raw_text=raw_json,
                    out_tokens=u_out,
                    reason="asked_present_files",
                    asked_files=requested_again,
                )

            summary_txt = (plan_data.get("summary") or "").strip()
            if not (plan_data.get("steps") or []) and summary_txt and _FILLER_SUMMARY_RE.match(summary_txt):
                raise PlannerFailedError(
                    f"Вместо плана — отписка «{summary_txt[:60]}», out={u_out} ток.",
                    raw_text=raw_json,
                    out_tokens=u_out,
                    reason="filler",
                )

            return {
                "plan": plan_data,
                "assigned_key": key_idx,
                "usage": {"input": u_in, "cached": u_cac, "output": u_out, "total": u_tot},
            }

        except Exception as e:
            last_err = e
            transient = is_transient_error(e)
            model_missing = _is_model_unavailable_error(e)
            empty_plan = isinstance(e, EmptyPlanError)
            key_kind = classify_key_error(e)
            if empty_plan and getattr(e, "reason", "") == "asked_present_files":
                asked_present_count += 1
            hopeless = empty_plan and getattr(e, "reason", "") == "asked_present_files" and asked_present_count >= 2

            can_switch_model = (transient or model_missing or key_kind == "rate_limit") and (model_pos + 1 < len(model_chain))
            if key_kind == "rate_limit":
                key_pool.register_key_error(key_idx, model=attempt_model, exc=e)

            if (transient or empty_plan or model_missing or key_kind == "rate_limit") and not hopeless and attempt < attempts - 1:
                if can_switch_model:
                    model_pos += 1
                    next_m = model_chain[model_pos].replace("models/", "")
                    delay = 0.5 if model_missing else 1.5
                    reason = "модель недоступна" if model_missing else ("лимит модели" if key_kind == "rate_limit" else "перегрузка модели")
                    logger.warning(
                        f"⚠️ [PLANNER FALLBACK {attempt + 1}/{attempts}] {attempt_model}: {reason} "
                        f"({type(e).__name__}: {str(e)[:140]}) → переключаюсь на {next_m} через {delay:.1f}с"
                    )
                    if status_callback:
                        await status_callback({"status": f"{attempt_model.replace('models/', '')} перегружена, переключаюсь на {next_m}..."})
                else:
                    delay = PLANNER_RETRY_DELAYS[attempt] if attempt < len(PLANNER_RETRY_DELAYS) else 3.0
                    reason = "пустой план" if empty_plan else "временная ошибка бэкенда"
                    logger.warning(
                        f"⚠️ [PLANNER RETRY {attempt + 1}/{attempts}] {reason} "
                        f"({type(e).__name__}: {str(e)[:160]}) — повтор на другом ключе через {delay:.1f}с..."
                    )
                    if status_callback:
                        await status_callback({"status": f"Планировщик не справился ({reason}), повтор через {delay:.1f}с..."})
                await asyncio.sleep(delay)
                continue

            if empty_plan:
                logger.warning(
                    f"⚠️ [PLANNER EMPTY] План не получен (попыток: {attempt + 1}/{attempts}) — "
                    f"возвращаем ошибку вместо «Готово.»: {str(e)[:300]}"
                )
                raise

            logger.warning(f"⚠️ [PLANNER ERROR] {attempt_model}: {e}")
            if not transient and not model_missing and key_kind:
                key_pool.register_key_error(key_idx, model=attempt_model, exc=e)
            raise

    if isinstance(last_err, EmptyPlanError) and not isinstance(last_err, PlannerFailedError):
        raise PlannerFailedError(
            str(last_err), raw_text=last_raw_text, out_tokens=last_out_tokens
        )
    raise last_err or last_empty


run_direct_hydrogen = run_direct