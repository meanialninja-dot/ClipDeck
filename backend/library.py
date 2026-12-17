"""SQLite-backed video library manager for ClipDeck (with in-memory stats caching)."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import get_app_data_dir, get_cache_dir

SUPPORTED_VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi"}


def _make_clip_id(file_path: Path) -> str:
    return hashlib.sha1(str(file_path.resolve()).lower().encode("utf-8")).hexdigest()[:16]


def _is_inside_dir(file_path_str: str, parent_dir: Path) -> bool:
    try:
        p_norm = os.path.normcase(str(Path(file_path_str).resolve()))
        d_norm = os.path.normcase(str(parent_dir.resolve()))
        return os.path.commonpath([p_norm, d_norm]) == d_norm
    except (OSError, ValueError):
        return False


class ClipLibrary:
    """Manages clip indexing, metadata, tags, favorites, and folder synchronization."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (get_app_data_dir() / "library.db")
        self._lock = threading.Lock()
        self._deleting_ids: set[str] = set()
        self._stats_cache: dict[str, Any] | None = None
        self._init_db()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS clips (
                    id TEXT PRIMARY KEY,
                    file_path TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    game TEXT NOT NULL DEFAULT 'Desktop',
                    category TEXT NOT NULL DEFAULT 'clip',
                    duration REAL NOT NULL DEFAULT 0,
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    fps REAL NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    favorite INTEGER NOT NULL DEFAULT 0,
                    tags TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT '',
                    codec TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.commit()

    def _invalidate_stats(self) -> None:
        self._stats_cache = None

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["favorite"] = bool(d.get("favorite", 0))
        try:
            d["tags"] = json.loads(d.get("tags") or "[]")
        except Exception:
            d["tags"] = []
        d["filename"] = Path(d["file_path"]).name
        d["exists"] = Path(d["file_path"]).is_file()
        return d

    def upsert_clip(
        self,
        file_path: Path,
        probe_info: dict[str, Any] | None = None,
        title: str | None = None,
        game: str | None = None,
        category: str = "clip",
        tags: list[str] | None = None,
        overwrite_meta: bool = False,
    ) -> dict[str, Any]:
        resolved = file_path.resolve()
        clip_id = _make_clip_id(resolved)
        stat = resolved.stat()
        info = probe_info or {}

        def _num(val: Any, fallback: float, cast):
            if val is None:
                return cast(fallback)
            try:
                return cast(val)
            except (TypeError, ValueError, OverflowError):
                return cast(fallback)

        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
            if existing:
                new_title = title if (overwrite_meta and title) else existing["title"]
                new_game = game if (overwrite_meta and game is not None) else existing["game"]
                new_category = category if (overwrite_meta and category) else existing["category"]
                new_tags = json.dumps(tags, ensure_ascii=False) if (overwrite_meta and tags is not None) else existing["tags"]
                codec_val = str(info["codec"]) if info.get("codec") is not None else str(existing["codec"] or "")
                conn.execute(
                    """
                    UPDATE clips
                    SET file_path = ?, title = ?, game = ?, category = ?, tags = ?, duration = ?, width = ?, height = ?, fps = ?, size_bytes = ?, codec = ?
                    WHERE id = ?
                    """,
                    (
                        str(resolved),
                        new_title,
                        new_game,
                        new_category,
                        new_tags,
                        _num(info.get("duration"), existing["duration"], float),
                        _num(info.get("width"), existing["width"], int),
                        _num(info.get("height"), existing["height"], int),
                        _num(info.get("fps"), existing["fps"], float),
                        int(stat.st_size),
                        codec_val,
                        clip_id,
                    ),
                )
            else:
                clip_title = title or resolved.stem.replace("_", " ")
                clip_game = game or _infer_game_from_filename(resolved.stem)
                clip_tags = json.dumps(tags or [], ensure_ascii=False)
                codec_val = str(info["codec"]) if info.get("codec") is not None else ""
                conn.execute(
                    """
                    INSERT INTO clips (
                        id, file_path, title, game, category,
                        duration, width, height, fps, size_bytes,
                        created_at, favorite, tags, notes, codec
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, '', ?)
                    """,
                    (
                        clip_id,
                        str(resolved),
                        clip_title,
                        clip_game,
                        category,
                        _num(info.get("duration"), 0.0, float),
                        _num(info.get("width"), 0, int),
                        _num(info.get("height"), 0, int),
                        _num(info.get("fps"), 0.0, float),
                        int(stat.st_size),
                        float(stat.st_mtime),
                        clip_tags,
                        codec_val,
                    ),
                )
            conn.commit()
            self._invalidate_stats()
            row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
            return self._row_to_dict(row)

    def sync_folder(self, clips_dir: Path, probe_fn) -> dict[str, int]:
        """Scan clips_dir for new/updated videos and prune missing or out-of-folder files."""
        clips_dir.mkdir(parents=True, exist_ok=True)
        resolved_clips_dir = clips_dir.resolve()
        found_paths: set[str] = set()
        added = 0
        removed = 0

        existing_map: dict[str, tuple[str, int, str]] = {}
        with self._lock, self._connect() as conn:
            for row in conn.execute("SELECT id, file_path, size_bytes FROM clips"):
                norm_key = os.path.normcase(str(row["file_path"]))
                existing_map[norm_key] = (row["id"], row["size_bytes"], str(row["file_path"]))

        try:
            entries = sorted(clips_dir.rglob("*"))
        except OSError:
            entries = []

        for entry in entries:
            try:
                if not entry.is_file():
                    continue
                if entry.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
                    continue
                if entry.name.startswith(".tmp_") or entry.name.endswith(".part"):
                    continue
                resolved_str = str(entry.resolve())
                norm_key = os.path.normcase(resolved_str)
                size = entry.stat().st_size
                if size < 1024:
                    continue
                found_paths.add(norm_key)

                prev = existing_map.get(norm_key)
                if prev is None or prev[1] != size:
                    with self._lock:
                        if _make_clip_id(entry) in self._deleting_ids:
                            continue
                    probe_info = probe_fn(entry) if probe_fn else {}
                    cat = "edited" if "_trim" in entry.stem or "_edit" in entry.stem or "_merged" in entry.stem else (
                        "recording" if entry.stem.startswith("REC_") else "clip"
                    )
                    inferred_game: str | None = None
                    if entry.parent.resolve() != resolved_clips_dir:
                        inferred_game = entry.parent.name.replace("_", " ").strip() or None
                    self.upsert_clip(entry, probe_info=probe_info, game=inferred_game, category=cat)
                    if prev is None:
                        added += 1
            except (FileNotFoundError, OSError):
                continue

        with self._lock, self._connect() as conn:
            for norm_key, (clip_id, _, raw_path) in existing_map.items():
                in_dir = _is_inside_dir(raw_path, resolved_clips_dir)
                exists_on_disk = Path(raw_path).is_file()
                if (not in_dir) or (norm_key not in found_paths and not exists_on_disk):
                    conn.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
                    _cleanup_clip_cache(clip_id)
                    removed += 1
            conn.commit()
            if removed > 0 or added > 0:
                self._invalidate_stats()

        return {"added": added, "removed": removed, "total": len(found_paths)}

    def list_clips(
        self,
        search: str = "",
        game: str = "",
        category: str = "",
        favorite_only: bool = False,
        sort_by: str = "newest",
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM clips WHERE 1=1"
        params: list[Any] = []

        if search and search.strip():
            raw_q = search.strip()
            esc_q = raw_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{esc_q}%"
            query += (
                " AND (title LIKE ? ESCAPE '\\' OR game LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM json_each(clips.tags) WHERE value LIKE ? ESCAPE '\\') "
                "OR notes LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like, like])
        if game and game != "all":
            query += " AND game = ?"
            params.append(game)
        if category and category != "all":
            query += " AND category = ?"
            params.append(category)
        if favorite_only:
            query += " AND favorite = 1"

        order_map = {
            "newest": "created_at DESC",
            "oldest": "created_at ASC",
            "longest": "duration DESC",
            "shortest": "duration ASC",
            "largest": "size_bytes DESC",
            "title": "title COLLATE NOCASE ASC",
        }
        query += f" ORDER BY {order_map.get(sort_by, 'created_at DESC')}"

        with self._lock, self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_clip(self, clip_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def get_games(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT game, COUNT(*) as count FROM clips GROUP BY game ORDER BY count DESC, game ASC"
            ).fetchall()
            return [{"game": r["game"], "count": r["count"]} for r in rows]

    def get_stats(self) -> dict[str, Any]:
        """Return cached clip count, total size, and duration (zero disk I/O between mutations)."""
        with self._lock:
            if self._stats_cache is not None:
                return dict(self._stats_cache)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as count, COALESCE(SUM(size_bytes), 0) as total_bytes, COALESCE(SUM(duration), 0) as total_duration FROM clips"
            ).fetchone()
            self._stats_cache = {
                "count": int(row["count"]),
                "total_bytes": int(row["total_bytes"]),
                "total_duration": float(row["total_duration"]),
            }
            return dict(self._stats_cache)

    def update_clip(self, clip_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {"title", "game", "category", "favorite", "tags", "notes"}
        sets: list[str] = []
        vals: list[Any] = []
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k == "favorite":
                sets.append("favorite = ?")
                if isinstance(v, str):
                    fav_val = 0 if v.strip().lower() in ("", "0", "false", "no", "off") else 1
                else:
                    fav_val = 1 if v else 0
                vals.append(fav_val)
            elif k == "tags":
                if isinstance(v, str):
                    tag_list = [t.strip() for t in v.split(",") if t.strip()]
                elif isinstance(v, list):
                    tag_list = [str(t).strip() for t in v if str(t).strip()]
                else:
                    tag_list = []
                sets.append("tags = ?")
                vals.append(json.dumps(tag_list, ensure_ascii=False))
            else:
                sets.append(f"{k} = ?")
                vals.append("" if v is None else str(v).strip())

        if not sets:
            return self.get_clip(clip_id)

        vals.append(clip_id)
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE clips SET {', '.join(sets)} WHERE id = ?", vals)
            conn.commit()
            row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def delete_clip_detailed(self, clip_id: str, delete_file: bool = True, skip_if_favorite: bool = False) -> tuple[bool, str]:
        """Delete a clip from disk (with retry on Windows file lock) and SQLite, returning (ok, reason)."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
            if not row:
                return False, "Clip not found."
            if skip_if_favorite and bool(row["favorite"]):
                return False, "Clip is favorited."
            saved_row = dict(row)
            cur = conn.execute(
                "DELETE FROM clips WHERE id = ? AND (? = 0 OR favorite = 0)",
                (clip_id, 1 if skip_if_favorite else 0),
            )
            conn.commit()
            if cur.rowcount == 0:
                return False, "Clip is favorited."
            self._deleting_ids.add(clip_id)
            self._invalidate_stats()
        try:
            if delete_file:
                path = Path(saved_row["file_path"])
                if path.is_file():
                    last_err: Exception | None = None
                    for attempt in range(5):
                        try:
                            path.unlink()
                            last_err = None
                            break
                        except PermissionError as exc:
                            last_err = exc
                            if attempt < 4:
                                time.sleep(0.1)
                        except FileNotFoundError:
                            last_err = None
                            break
                        except OSError as exc:
                            last_err = exc
                            break
                    if last_err is not None:
                        with self._lock, self._connect() as conn:
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO clips (
                                    id, file_path, title, game, category,
                                    duration, width, height, fps, size_bytes,
                                    created_at, favorite, tags, notes, codec
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    saved_row["id"], saved_row["file_path"], saved_row["title"],
                                    saved_row["game"], saved_row["category"], saved_row["duration"],
                                    saved_row["width"], saved_row["height"], saved_row["fps"],
                                    saved_row["size_bytes"], saved_row["created_at"],
                                    saved_row["favorite"], saved_row["tags"], saved_row["notes"],
                                    saved_row["codec"],
                                ),
                            )
                            conn.commit()
                            self._invalidate_stats()
                        return False, f"Could not delete clip file (it may be open or locked): {last_err}"
            _cleanup_clip_cache(clip_id)
            return True, ""
        finally:
            with self._lock:
                self._deleting_ids.discard(clip_id)

    def delete_clip(self, clip_id: str, delete_file: bool = True) -> bool:
        ok, _ = self.delete_clip_detailed(clip_id, delete_file=delete_file)
        return ok

    def prune_to_storage_limit(self, max_gb: float) -> int:
        """Delete oldest non-favorite clips until total library size is under max_gb."""
        try:
            limit_gb = float(max_gb)
        except (TypeError, ValueError, OverflowError):
            return 0
        if not math.isfinite(limit_gb) or limit_gb <= 0:
            return 0
        limit_bytes = int(limit_gb * (1024 ** 3))

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) as total_bytes FROM clips"
            ).fetchone()
            total_bytes = int(row["total_bytes"]) if row else 0
            if total_bytes <= limit_bytes:
                return 0
            candidates = conn.execute(
                "SELECT id, size_bytes FROM clips WHERE favorite = 0 ORDER BY created_at ASC"
            ).fetchall()
            candidate_list = [(str(r["id"]), int(r["size_bytes"] or 0)) for r in candidates]

        pruned = 0
        for clip_id, size_bytes in candidate_list:
            if total_bytes <= limit_bytes:
                break
            ok, _ = self.delete_clip_detailed(clip_id, delete_file=True, skip_if_favorite=True)
            if ok:
                total_bytes = max(0, total_bytes - size_bytes)
                pruned += 1
        return pruned


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^\d{2}-\d{2}-\d{2}$")
_EDIT_SUFFIXES = {"trim", "edit", "merged", "clip", "rec", "recording", "replay", "discord_10mb", "discord_25mb", "youtube", "quality"}


def _infer_game_from_filename(stem: str) -> str:
    """Extract game name from ClipDeck filenames regardless of token order."""
    parts = [p for p in stem.split("_") if p]
    if parts and parts[0].upper() in ("REC", "CLIP"):
        parts = parts[1:]
    while parts and (parts[-1].lower() in _EDIT_SUFFIXES or parts[-1].isdigit()):
        parts.pop()
    game_parts = [p for p in parts if not (_DATE_RE.match(p) or _TIME_RE.match(p))]
    name = " ".join(game_parts).strip()
    return name if name else "Desktop"


def _cleanup_clip_cache(clip_id: str) -> None:
    cache_dir = get_cache_dir()
    targets = {
        cache_dir / f"{clip_id}_thumb.jpg",
        cache_dir / f"{clip_id}_strip.jpg",
        *cache_dir.glob(f"{clip_id}*"),
    }
    for p in targets:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
