"""轻量的个人常用地点记忆（SQLite）。Agent 可在地点首次确定后自动保存。"""
import sqlite3
from pathlib import Path
from schema import PlaceCandidate


class MemoryService:
    def __init__(self, db_path: str):
        self.db_path = str(Path(db_path).expanduser())
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS saved_places (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    alias TEXT NOT NULL,
                    name TEXT NOT NULL,
                    address TEXT NOT NULL DEFAULT '',
                    poi_id TEXT,
                    kind TEXT NOT NULL DEFAULT 'other',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    is_valid INTEGER NOT NULL DEFAULT 1,
                    UNIQUE (user_id, alias)
                )
            """)
            # 兼容早期数据库：如果没有 updated_at 列，则补上。
            columns = {row[1] for row in conn.execute("PRAGMA table_info(saved_places)")}
            if "updated_at" not in columns:
                conn.execute("ALTER TABLE saved_places ADD COLUMN updated_at TEXT")
            if "is_valid" not in columns:
                conn.execute("ALTER TABLE saved_places ADD COLUMN is_valid INTEGER NOT NULL DEFAULT 1")

    def _conn(self):
        return sqlite3.connect(self.db_path)

    @staticmethod
    def _normal(value: str) -> str:
        return "".join((value or "").split()).lower()

    def remember_place(self, user_id: str, alias: str, place: PlaceCandidate,
                       kind: str = "other") -> None:
        """Agent 内部使用：地点已确定后直接保存/覆盖，不再额外询问用户。"""
        alias = (alias or "").strip()
        if not user_id.strip() or not alias or not place.name.strip():
            raise ValueError("用户ID、别名与地点名称不可为空")
        if kind not in {"home", "hospital", "relative", "work", "other"}:
            raise ValueError("未知地点类型")
        with self._conn() as conn:
            conn.execute("""
                INSERT INTO saved_places (user_id,alias,name,address,poi_id,kind,created_at,updated_at)
                VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
                ON CONFLICT (user_id,alias)
                DO UPDATE SET name=excluded.name,address=excluded.address,
                              poi_id=excluded.poi_id,kind=excluded.kind,
                              updated_at=CURRENT_TIMESTAMP,is_valid=1
            """, (user_id, alias, place.name.strip(), place.address,
                  place.poi_id, kind))

    def save_place(self, user_id: str, alias: str, place: PlaceCandidate,
                   kind: str = "other", user_consented: bool = False):
        """兼容手动管理命令；交互式 Agent 使用 remember_place 自动保存。"""
        if not user_consented:
            raise PermissionError("手动保存地点前必须获得用户明确同意")
        self.remember_place(user_id, alias, place, kind)

    def get_by_alias(self, user_id: str, alias: str) -> PlaceCandidate | None:
        """按常用别名精确读取。后续说‘回家’时使用此方法，不调用地图 API。"""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT name,address,poi_id FROM saved_places WHERE user_id=? AND is_valid=1 AND lower(replace(alias,' ',''))=? ORDER BY id DESC LIMIT 1",
                (user_id, self._normal(alias)),
            ).fetchone()
        if not row:
            return None
        name, address, poi_id = row
        return PlaceCandidate(name=name, address=address or "", poi_id=poi_id, source="memory")

    def find_alias_in_text(self, user_id: str, text: str) -> tuple[str, PlaceCandidate] | None:
        """找出用户话语中最长的已保存别名，避免‘儿子家’误命中‘家’。"""
        norm_text = self._normal(text)
        if not norm_text:
            return None
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT alias,name,address,poi_id FROM saved_places WHERE user_id=? AND is_valid=1 ORDER BY length(alias) DESC, id DESC",
                (user_id,),
            ).fetchall()
        for alias, name, address, poi_id in rows:
            if self._normal(alias) and self._normal(alias) in norm_text:
                return alias, PlaceCandidate(
                    name=name, address=address or "", poi_id=poi_id, source="memory"
                )
        return None

    def search(self, user_id: str, query: str) -> list[PlaceCandidate]:
        query = (query or "").strip()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT alias,name,address,poi_id,kind FROM saved_places WHERE user_id=? AND is_valid=1 ORDER BY id DESC LIMIT 50",
                (user_id,),
            ).fetchall()
        matches = []
        norm_query = self._normal(query)
        for alias, name, address, poi_id, kind in rows:
            norm_alias = self._normal(alias)
            by_alias = bool(norm_query and (norm_alias in norm_query or norm_query in norm_alias))
            by_hospital = ("医院" in query or "看病" in query) and kind == "hospital"
            if by_alias or by_hospital:
                matches.append(PlaceCandidate(name=name, address=address or "",
                                              poi_id=poi_id, source="memory"))
        return matches[:6]

    def list_places(self, user_id: str, include_invalid: bool = False) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT alias,name,address,kind,is_valid FROM saved_places WHERE user_id=? "
                "AND (is_valid=1 OR ?=1) ORDER BY id DESC", (user_id, int(include_invalid))
            ).fetchall()
        return [dict(alias=a, name=n, address=addr, kind=k, is_valid=bool(valid))
                for a, n, addr, k, valid in rows]

    def invalidate_place(self, user_id: str, alias: str) -> None:
        """用户否定地址后停止采用旧记录；保留内容，核实新地址后重新启用。"""
        with self._conn() as conn:
            conn.execute(
                "UPDATE saved_places SET is_valid=0,updated_at=CURRENT_TIMESTAMP "
                "WHERE user_id=? AND lower(replace(alias,' ',''))=?",
                (user_id, self._normal(alias)),
            )

    def delete_place(self, user_id: str, alias: str) -> int:
        with self._conn() as conn:
            cursor = conn.execute("DELETE FROM saved_places WHERE user_id=? AND alias=?", (user_id, alias))
            return cursor.rowcount
