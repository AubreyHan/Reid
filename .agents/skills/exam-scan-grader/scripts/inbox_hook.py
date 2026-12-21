#!/usr/bin/env python3
"""Antigravity PreInvocation hook: notify agent when scanned exams sit in inbox."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

TRIGGER_KEYWORDS = (
    "批改",
    "改卷",
    "阅卷",
    "确认",
    "扫完",
    "扫描",
    "试卷",
    "刚扫",
    "重扫",
    "作废",
    "清空",
    "scan",
    "grade",
    "inbox",
)


def _get_cache_root() -> Path:
    env_root = os.environ.get("REID_SCAN_CACHE_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path.home() / "Library" / "Caches" / "reid-exam-scans"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _state_file(payload: dict[str, Any], cache_root: Path) -> Path:
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if art_dir:
        return Path(art_dir) / "scratch" / ".exam_scan_hook_state.json"
    return cache_root / ".hook_state.json"


def _has_trigger_keyword(text: str) -> bool:
    low = text.lower()
    return any(kw in low for kw in TRIGGER_KEYWORDS)


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            print("{}")
            return 0

        # Only run once at the start of a turn (not before every tool follow-up).
        if int(payload.get("invocationNum", 0)) != 0:
            print("{}")
            return 0

        cache_root = _get_cache_root()
        pending_path = cache_root / "inbox" / "pending.json"
        conv_id = str(payload.get("conversationId") or "default")
        st_path = _state_file(payload, cache_root)

        pending = _read_json(pending_path)
        pages = pending.get("pages") if isinstance(pending.get("pages"), list) else []
        if not pages:
            state = _read_json(st_path)
            if conv_id in state:
                state.pop(conv_id, None)
                try:
                    _write_json_atomic(st_path, state)
                except Exception:
                    pass
            print("{}")
            return 0

        skipped = pending.get("skipped_blank") if isinstance(pending.get("skipped_blank"), list) else []
        updated_at = str(pending.get("updated_at") or "")
        fingerprint = f"{updated_at}|{len(pages)}|{pages[-1]}"
        last_input = str(payload.get("lastUserInput") or "")

        state = _read_json(st_path)
        triggered = _has_trigger_keyword(last_input)
        if not triggered and state.get(conv_id) == fingerprint:
            print("{}")
            return 0

        state[conv_id] = fingerprint
        try:
            _write_json_atomic(st_path, state)
        except Exception:
            pass

        msg = (
            f"[exam-scan-inbox] 本地扫描收件箱现有待批改试卷：保留 {len(pages)} 页"
            f"（自动跳过空白背页 {len(skipped)} 页），最近扫描时间 {updated_at}。\n"
            f"- 如果用户当前意图是确认扫完、查看或批改刚扫描的试卷："
            f"先读取 .agents/skills/exam-scan-grader/SKILL.md，立即执行 "
            f"`python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py inbox claim` "
            f"取出归档（自动加锁避免与扫描中批次冲突），再用 read_file(MediaResolution=high) 逐页批改。\n"
            f"- 如果用户表示作废或重扫：执行 "
            f"`python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py inbox discard`。\n"
            f"- 如果用户只是在聊无关话题：正常回答，不要认领/清空收件箱，仅在回复末尾简短提醒一句“（收件箱现有 {len(pages)} 页待批改试卷，需要时回复‘批改’即可）” 。"
        )
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
