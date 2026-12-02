"""Local storage for reusable prompt templates and recent rewrites."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

from . import backend


@dataclass(frozen=True)
class BookmarkItem:
    id: str
    title: str
    content: str
    style_mode: str = "concise"


@dataclass(frozen=True)
class HistoryItem:
    id: str
    original: str
    optimized: str
    style_mode: str = "concise"
    prompt_scene: str = "general"


MAX_HISTORY = 5
_DEFAULTS = (
    BookmarkItem(
        "default-explain", "零基础通俗科普讲解",
        "请把我接下来提供的概念或问题，当作给完全没有专业背景的新手朋友讲解：\n"
        "1. 先用一句生活中的大白话打比方说明它到底是什么；\n"
        "2. 分 3 个核心要点讲清它的工作原理或来龙去脉；\n"
        "3. 避免堆砌未解释的专业术语，如必须提及请紧跟括号通俗解释。\n\n"
        "我想了解的内容是：",
    ),
    BookmarkItem(
        "default-actions", "杂乱笔记整理为行动清单",
        "请帮我将下方的零散记录整理成结构清晰的摘要与待办清单：\n"
        "1. 【核心结论】用 2~3 句话概括最关键的信息；\n"
        "2. 【分类要点】按逻辑主题归类梳理，去除口水话；\n"
        "3. 【下一步行动】提取所有待办事项，按优先级列出具体动作。\n\n"
        "原始记录如下：\n",
    ),
)
_mutation_lock = Lock()


def _path(path: Path | None) -> Path:
    return backend.CONFIG_DIR / "bookmarks.json" if path is None else path


def load_bookmarks(path: Path | None = None) -> list[BookmarkItem]:
    try:
        data = json.loads(_path(path).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError
        items = [BookmarkItem(**record) for record in data]
        if any(not all(isinstance(field, str) and field.strip()
                       for field in (item.id, item.title, item.content, item.style_mode))
               or item.style_mode not in ("concise", "detailed") for item in items):
            raise ValueError
        if len({item.id for item in items}) != len(items):
            raise ValueError
        return items
    except FileNotFoundError:
        return list(_DEFAULTS)
    except (OSError, ValueError, TypeError):
        raise RuntimeError("无法读取提示词书签，请检查 bookmarks.json。") from None


def _save(path: Path, items: list[BookmarkItem] | list[HistoryItem]) -> None:
    backend._write_bytes(path, json.dumps([asdict(item) for item in items],
                                          ensure_ascii=False, indent=2).encode("utf-8"))


def add_bookmark(content: str, title: str | None = None, style_mode: str = "concise",
                 path: Path | None = None) -> BookmarkItem:
    normalized = content.strip()
    if not normalized:
        raise ValueError("请先输入要收藏的提示词。")
    if style_mode not in ("concise", "detailed"):
        raise ValueError("提示词档位须为 concise 或 detailed。")
    destination = _path(path)
    with _mutation_lock:
        items = load_bookmarks(destination)
        for item in items:
            if item.content.strip() == normalized:
                return item
        first_line = normalized.splitlines()[0].strip()
        generated = first_line if len(first_line) <= 24 else first_line[:23] + "…"
        item = BookmarkItem(uuid4().hex, (title or "").strip() or generated, content, style_mode)
        _save(destination, [item, *items])
        return item


def delete_bookmark(bookmark_id: str, path: Path | None = None) -> bool:
    destination = _path(path)
    with _mutation_lock:
        items = load_bookmarks(destination)
        remaining = [item for item in items if item.id != bookmark_id]
        if len(remaining) == len(items):
            return False
        _save(destination, remaining)
        return True


def search_bookmarks(query: str, items: list[BookmarkItem]) -> list[BookmarkItem]:
    needle = query.strip().casefold()
    return [item for item in items if needle in item.title.casefold() or needle in item.content.casefold()]


def _history_path(path: Path | None) -> Path:
    return backend.CONFIG_DIR / "history.json" if path is None else path


def load_history(path: Path | None = None) -> list[HistoryItem]:
    try:
        records = json.loads(_history_path(path).read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise RuntimeError("无法读取最近改写，请检查 history.json。") from None

    items = []
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        item = HistoryItem(record.get("id"), record.get("original"), record.get("optimized"),
                           record.get("style_mode", "concise"), record.get("prompt_scene", "general"))
        if (not all(isinstance(value, str) for value in (item.id, item.original, item.optimized))
                or not item.id.strip() or not item.optimized.strip() or item.id in seen
                or item.style_mode not in ("concise", "detailed")
                or item.prompt_scene not in ("general", "coding", "writing")):
            continue
        items.append(item)
        seen.add(item.id)
        if len(items) == MAX_HISTORY:
            break
    return items


def add_history(original: str, optimized: str, *, style_mode="concise", prompt_scene="general",
                path: Path | None = None) -> HistoryItem:
    normalized = optimized.strip()
    if not normalized:
        return HistoryItem("", original, optimized, style_mode, prompt_scene)
    destination = _history_path(path)
    with _mutation_lock:
        items = load_history(destination)
        item_id = items.pop(0).id if items and items[0].optimized.strip() == normalized else uuid4().hex
        item = HistoryItem(item_id, original, optimized, style_mode, prompt_scene)
        _save(destination, [item, *items[:MAX_HISTORY - 1]])
        return item


def delete_history(history_id: str, path: Path | None = None) -> bool:
    destination = _history_path(path)
    with _mutation_lock:
        items = load_history(destination)
        remaining = [item for item in items if item.id != history_id]
        if len(remaining) == len(items):
            return False
        _save(destination, remaining)
        return True
