"""SQLite 状态与流水。

schema 与旧容器完全一致（kv / action_log / ledger），因此切换时可以直接复制
旧库文件。差异只在实现：路径由插件数据目录提供，读写全部包在可重入锁里，
连接串 ``check_same_thread=False`` + WAL + busy_timeout，因为宿主调度器是多线程的。
"""
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS action_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
  status TEXT NOT NULL, detail TEXT, at_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ledger (
  row_id INTEGER PRIMARY KEY, kind TEXT, amount INTEGER, created_at_ms INTEGER,
  label TEXT, source TEXT);
CREATE INDEX IF NOT EXISTS idx_action_time ON action_log(action, at_ms);
"""

__all__ = ["SCHEMA", "Store"]


class Store:
    """插件状态库：kv 键值、动作日志、银元流水。"""

    def __init__(self, path: str):
        """记录数据库路径；真正建表在 init()。"""
        self.path = str(path)
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None

    def _conn(self) -> sqlite3.Connection:
        """返回复用的持久连接（首次调用时建立）。

        早期版本每次操作新建连接：聊天任务 15 秒一轮、每轮十几次 kv 读写，
        connect/pragma/close 的开销积少成多。单连接 + 可重入锁即可保证
        多线程调度器下的安全（check_same_thread=False）。
        """
        if self._db is None:
            conn = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._db = conn
        return self._db

    def init(self) -> None:
        """建表并补齐旧库缺失的列（重复调用安全）。"""
        with self._lock:
            conn = self._conn()
            conn.executescript(SCHEMA)
            for ddl in ("ALTER TABLE ledger ADD COLUMN label TEXT",
                        "ALTER TABLE ledger ADD COLUMN source TEXT"):
                try:
                    conn.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            conn.commit()

    def kv_get(self, key: str) -> str | None:
        """读取键值，缺失返回 None。"""
        with self._lock:
            row = self._conn().execute(
                "SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def kv_set(self, key: str, value: str) -> None:
        """写入或覆盖键值。"""
        with self._lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            conn.commit()

    def kv_delete(self, key: str) -> None:
        """删除键值（停止键、临时游标用）。"""
        with self._lock:
            conn = self._conn()
            conn.execute("DELETE FROM kv WHERE key = ?", (key,))
            conn.commit()

    def log_action(self, action: str, status: str, detail: str = "",
                   at_ms: int | None = None) -> int:
        """记一条动作日志，返回自增 id。"""
        if at_ms is None:
            at_ms = int(time.time() * 1000)
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                "INSERT INTO action_log(action, status, detail, at_ms) VALUES(?, ?, ?, ?)",
                (action, status, detail, int(at_ms)),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def add_ledger_row(self, row_id: int, kind: str, amount: int, created_at_ms: int,
                       label: str = "", source: str = "") -> bool:
        """按 row_id 去重插入流水，返回是否为新插入。"""
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                "INSERT OR IGNORE INTO ledger(row_id, kind, amount, created_at_ms, label, source) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (int(row_id), kind, int(amount), int(created_at_ms), label, source),
            )
            conn.commit()
            return cur.rowcount == 1

    def upgrade_ledger_kind(self, row_id: int, kind: str,
                            only_from: tuple = ("random_drop",)) -> bool:
        """把已入库的通用分类改判为精确分类，返回是否发生改动。

        ``wallet.poll_ledger`` 按服务端 type 先入库；游戏掉落在全量流水里的
        type 也是 ``random_drop``，随后 ``gamedrops.poll_drops`` 用
        ``?gameDrops=1`` 的权威筛选把它改判为 ``gameDrop``。只改 kind，
        不造新行、不改金额与时间戳，保证不重复计数、也不丢分类。
        """
        if not only_from:
            return False
        placeholders = ",".join("?" for _ in only_from)
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                f"UPDATE ledger SET kind = ? WHERE row_id = ? AND kind IN ({placeholders})",
                (kind, int(row_id), *only_from),
            )
            conn.commit()
            return cur.rowcount == 1

    def ledger_page(self, limit: int = 200, offset: int = 0) -> list[dict]:
        """分页取流水，按时间倒序。"""
        with self._lock:
            rows = self._conn().execute(
                "SELECT row_id, kind, label, amount, source, created_at_ms FROM ledger "
                "ORDER BY created_at_ms DESC, row_id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [
            {"id": r[0], "kind": r[1], "label": r[2], "amount": r[3],
             "source": r[4], "at_ms": r[5]}
            for r in rows
        ]

    def ledger_count(self) -> int:
        """流水总行数。"""
        with self._lock:
            return self._conn().execute("SELECT COUNT(*) FROM ledger").fetchone()[0]

    def ledger_between(self, start_ms: int, end_ms: int) -> list[dict]:
        """取时间窗内的流水（左闭右开）。"""
        with self._lock:
            rows = self._conn().execute(
                "SELECT row_id, kind, label, amount, created_at_ms FROM ledger "
                "WHERE created_at_ms >= ? AND created_at_ms < ?",
                (int(start_ms), int(end_ms)),
            ).fetchall()
        return [
            {"id": r[0], "kind": r[1], "label": r[2], "amount": r[3], "created_at_ms": r[4]}
            for r in rows
        ]

    def last_action_at(self, action: str) -> int | None:
        """某动作最近一次发生时间（毫秒）。"""
        with self._lock:
            row = self._conn().execute(
                "SELECT MAX(at_ms) FROM action_log WHERE action = ?", (action,)
            ).fetchone()
        return row[0] if row and row[0] is not None else None

    def update_action_detail(self, log_id: int, detail: str) -> bool:
        """改写一条动作日志的 detail（十点半 PROBE 结算回填用）。"""
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                "UPDATE action_log SET detail = ? WHERE id = ?",
                (detail, int(log_id)),
            )
            conn.commit()
            return cur.rowcount == 1

    def action_log_by_id(self, log_id: int) -> dict | None:
        """按 id 取一条动作日志（十点半 PROBE 结算回填用）。"""
        with self._lock:
            row = self._conn().execute(
                "SELECT id, action, status, detail, at_ms FROM action_log WHERE id = ?",
                (int(log_id),),
            ).fetchone()
        if not row:
            return None
        return {"id": row[0], "action": row[1], "status": row[2],
                "detail": row[3], "at_ms": row[4]}

    def recent_action_logs(self, action: str, limit: int = 3,
                           since_ms: int | None = None) -> list[dict]:
        """按动作取最近结果；熔断统计必须用它，不能被别的动作稀释。"""
        sql = ("SELECT id, action, status, detail, at_ms FROM action_log "
               "WHERE action = ?")
        params: list = [action]
        if since_ms is not None:
            sql += " AND at_ms >= ?"
            params.append(int(since_ms))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn().execute(sql, params).fetchall()
        return [
            {"id": r[0], "action": r[1], "status": r[2], "detail": r[3], "at_ms": r[4]}
            for r in rows
        ]

    def recent_logs(self, limit: int = 100) -> list[dict]:
        """取最近的全局日志（页面展示用）。"""
        with self._lock:
            rows = self._conn().execute(
                "SELECT id, action, status, detail, at_ms FROM action_log ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {"id": r[0], "action": r[1], "status": r[2], "detail": r[3], "at_ms": r[4]}
            for r in rows
        ]
