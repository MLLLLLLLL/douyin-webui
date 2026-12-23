# services/history_db.py
"""历史记录数据库操作层 — 操作日志 + 数据溯源"""

import json
import os
import random
import re
import string
import threading
from datetime import datetime
from typing import Optional, List, Dict, Any

import sqlite3
from datetime import timedelta

from loguru import logger
from utils.app_paths import get_runtime_root

_DISABLE_AUDIT_ENV = "DOUYIN_GET_DISABLE_HISTORY_AUDIT"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def history_audit_disabled() -> bool:
    """是否跳过历史审计写入。

    本函数是 `DOUYIN_GET_DISABLE_HISTORY_AUDIT` 的唯一解析实现。
    pytest 通过 conftest 默认置 1，避免测试进程污染真实历史库。
    """
    return os.environ.get(_DISABLE_AUDIT_ENV, "").strip().lower() in _TRUE_VALUES


def _generate_operation_id() -> str:
    """生成操作 ID: OP{YYYYMMDD}_{HHMMSS}_{4位随机}"""
    now = datetime.now()
    date_part = now.strftime("%Y%m%d")
    time_part = now.strftime("%H%M%S")
    suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return f"OP{date_part}_{time_part}_{suffix}"


# ——— 单连接封装（与现有 BaseDatabase 模式一致，但更轻量） ———

class HistoryDatabase:
    """历史记录数据库操作，复用现有 douyin.db"""

    _instances: Dict[str, 'HistoryDatabase'] = {}
    _lock = threading.Lock()

    def __new__(cls) -> 'HistoryDatabase':
        runtime_root = get_runtime_root()
        db_path = str(runtime_root / 'datas' / 'sqlite' / 'douyin.db')
        with cls._lock:
            if db_path not in cls._instances:
                instance = super().__new__(cls)
                instance.db_path = db_path
                instance._local = threading.local()
                cls._instances[db_path] = instance
        return cls._instances[db_path]

    def _get_conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, 'conn') or self._local.conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            # 多线程并发写（采集线程、web asyncio.to_thread）时等待锁而非立即抛
            # database is locked；与 services/collect/database.py 既有实践一致
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
        return self._local.conn

    def close_thread_conn(self) -> None:
        """关闭当前线程持有的数据库连接并清理线程局部状态。

        线程局部连接无自动关闭入口，工作线程结束前（如 finally 块）应调用
        本方法，避免 sqlite3 连接随线程退出而泄漏/句柄占用。
        """
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.warning(f"关闭历史记录数据库连接失败: {exc}")
            finally:
                self._local.conn = None

    def run_in_worker(self, fn, *args, **kwargs):
        """在调用线程内执行 fn，结束后关闭该线程持有的数据库连接。

        供 asyncio.to_thread 包裹使用（to_thread(self.run_in_worker, fn, ...)）：
        线程池线程长驻复用，线程局部连接不会随线程退出自动回收；本方法保证
        每次工作结束连接即释放。fn 内部的多次 execute/query 仍共享同一连接
        （复用逻辑不变），释放后再次调用会按需重建连接。
        """
        try:
            return fn(*args, **kwargs)
        finally:
            self.close_thread_conn()

    def execute(self, sql: str, params: tuple = ()) -> int:
        conn = self._get_conn()
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount

    def query(self, sql: str, params: tuple = ()) -> List[Dict]:
        cur = self._get_conn().execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def query_one(self, sql: str, params: tuple = ()) -> Optional[Dict]:
        cur = self._get_conn().execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row else None

    # ——— 建表 ———

    def ensure_tables(self) -> None:
        """创建历史记录相关表，追加溯源字段到现有表。幂等，可重复运行。"""
        conn = self._get_conn()
        cur = conn.cursor()

        # operation_logs 表
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS operation_logs (
                id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_value TEXT,
                status TEXT NOT NULL DEFAULT 'running',
                total_fetched INTEGER DEFAULT 0,
                total_new INTEGER DEFAULT 0,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_ms INTEGER,
                error_message TEXT,
                extra TEXT,
                deleted_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_oplogs_started_at ON operation_logs(started_at);
            CREATE INDEX IF NOT EXISTS idx_oplogs_mode ON operation_logs(mode);
            CREATE INDEX IF NOT EXISTS idx_oplogs_status ON operation_logs(status);
            CREATE INDEX IF NOT EXISTS idx_oplogs_deleted_at ON operation_logs(deleted_at);

            CREATE TABLE IF NOT EXISTS operation_log_details (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operation_id TEXT NOT NULL REFERENCES operation_logs(id),
                data_type TEXT NOT NULL,
                data_id TEXT NOT NULL,
                action TEXT NOT NULL DEFAULT 'discovered',
                captured_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_opdetail_opid ON operation_log_details(operation_id);
            CREATE INDEX IF NOT EXISTS idx_opdetail_data ON operation_log_details(data_type, data_id);
            CREATE INDEX IF NOT EXISTS idx_opdetail_captured ON operation_log_details(captured_at);
        """)

        # 为现有表追加溯源字段（幂等）
        _add_col_if_not_exists(cur, 'profiles', 'first_seen_at', 'TEXT')
        _add_col_if_not_exists(cur, 'profiles', 'last_seen_at', 'TEXT')
        _add_col_if_not_exists(cur, 'profiles', 'seen_count', 'INTEGER DEFAULT 1')
        _add_col_if_not_exists(cur, 'profiles', 'last_operation_id', 'TEXT')

        _add_col_if_not_exists(cur, 'videos', 'first_seen_at', 'TEXT')
        _add_col_if_not_exists(cur, 'videos', 'last_seen_at', 'TEXT')
        _add_col_if_not_exists(cur, 'videos', 'seen_count', 'INTEGER DEFAULT 1')
        _add_col_if_not_exists(cur, 'videos', 'last_operation_id', 'TEXT')

        _add_col_if_not_exists(cur, 'comments', 'first_seen_at', 'TEXT')
        _add_col_if_not_exists(cur, 'comments', 'last_seen_at', 'TEXT')
        _add_col_if_not_exists(cur, 'comments', 'seen_count', 'INTEGER DEFAULT 1')
        _add_col_if_not_exists(cur, 'comments', 'last_operation_id', 'TEXT')

        # 业务审计去重键（transcribe:<task_id> / live:<monitor_id>）：
        # 唯一索引保证同一业务事件只落一条审计记录（幂等迁移/补写依赖）
        _add_col_if_not_exists(cur, 'operation_logs', 'audit_key', 'TEXT')
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_oplogs_audit_key "
            "ON operation_logs(audit_key) WHERE audit_key IS NOT NULL"
        )

        conn.commit()

    # ——— 操作日志 CRUD ———

    def create_operation(self, mode: str, target_type: str,
                         target_value: str = None, extra: dict = None,
                         audit_key: str = None) -> str:
        """创建操作日志记录，返回 operation_id

        audit_key：业务侧稳定去重键（如 transcribe:<task_id> / live:<monitor_id>），
        配合唯一索引保证同一业务事件只落一条审计记录（幂等迁移/补写依赖）。
        """
        op_id = _generate_operation_id()
        now = datetime.now().isoformat(timespec='seconds')
        extra_json = json.dumps(extra, ensure_ascii=False) if extra else None
        self.execute(
            """INSERT INTO operation_logs
               (id, mode, target_type, target_value, status, started_at, extra, audit_key)
               VALUES (?, ?, ?, ?, 'running', ?, ?, ?)""",
            (op_id, mode, target_type, target_value, now, extra_json, audit_key)
        )
        return op_id

    def operation_exists_by_audit_key(self, audit_key: str) -> bool:
        """按业务审计键查询记录是否已存在（幂等迁移/补写用）。"""
        if not audit_key:
            return False
        row = self.query_one(
            "SELECT 1 AS x FROM operation_logs WHERE audit_key=?", (audit_key,)
        )
        return row is not None

    def finish_operation(self, operation_id: str, status: str,
                         total_fetched: int = 0, total_new: int = 0,
                         duration_ms: int = 0, error_message: str = None) -> None:
        """完成操作，更新状态和统计数据"""
        now = datetime.now().isoformat(timespec='seconds')
        self.execute(
            """UPDATE operation_logs SET
               status=?, total_fetched=?, total_new=?,
               finished_at=?, duration_ms=?, error_message=?
               WHERE id=?""",
            (status, total_fetched, total_new, now, duration_ms, error_message, operation_id)
        )

    def log_detail(self, operation_id: str, data_type: str,
                   data_id: str, action: str = 'discovered') -> None:
        """记录操作与数据的关联"""
        now = datetime.now().isoformat(timespec='seconds')
        self.execute(
            """INSERT INTO operation_log_details
               (operation_id, data_type, data_id, action, captured_at)
               VALUES (?, ?, ?, ?, ?)""",
            (operation_id, data_type, data_id, action, now)
        )

    def update_provenance(self, table: str, id_column: str, id_value: Any,
                          operation_id: str) -> None:
        """更新数据溯源字段（仅当数据行已存在时生效）

        用单条 UPDATE 原子完成读改写，避免多采集线程并发时 SELECT+UPDATE
        非原子导致 seen_count 递增丢失或 last_seen_at 乱序：
        - 首次（first_seen_at 为空）时由 COALESCE 填充当前时间；
        - 已见过的行 first_seen_at 保持原值，seen_count 恒 +1。
        """
        _validate_ident(table, id_column)
        now = datetime.now().isoformat(timespec='seconds')
        conn = self._get_conn()
        cur = conn.execute(
            f"UPDATE {table} SET first_seen_at=COALESCE(first_seen_at, ?), "
            f"last_seen_at=?, seen_count=COALESCE(seen_count,0)+1, "
            f"last_operation_id=? WHERE {id_column}=?",
            (now, now, operation_id, id_value)
        )
        conn.commit()
        if cur.rowcount == 0:
            # 数据尚未入库 — 溯源字段会在 StorageManager 插入时补齐，此处跳过
            return

    # ——— 查询方法 ———

    def list_operations(self, mode: str = None, status: str = None,
                        date_from: str = None, date_to: str = None,
                        q: str = None, page: int = 1, page_size: int = 20) -> Dict:
        """查询操作列表，支持分页和筛选"""
        conditions = ["deleted_at IS NULL"]
        params = []
        if mode and mode != 'all':
            conditions.append("mode=?")
            params.append(mode)
        if status and status != 'all':
            conditions.append("status=?")
            params.append(status)
        if date_from:
            conditions.append("started_at>=?")
            params.append(date_from)
        if date_to:
            # 结束日期按"当天一整天"处理：started_at 为 ISO 时间戳，与纯日期
            # 做字符串比较时当天任意时刻都大于纯日期（'T' 后缀），会把
            # 结束日期当天的记录全部漏掉；改为小于"次日零点"即可包含当天。
            try:
                end_next = (datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            except ValueError:
                # 非法日期格式回退为原字符串比较，不阻断查询
                end_next = date_to
            conditions.append("started_at<?")
            params.append(end_next)
        if q:
            conditions.append("target_value LIKE ?")
            params.append(f"%{q}%")

        where = " AND ".join(conditions)

        # 总数
        count_row = self.query_one(f"SELECT COUNT(*) as cnt FROM operation_logs WHERE {where}", tuple(params))
        total = count_row['cnt'] if count_row else 0

        # 分页
        offset = (page - 1) * page_size
        rows = self.query(
            f"SELECT * FROM operation_logs WHERE {where} ORDER BY started_at DESC LIMIT ? OFFSET ?",
            tuple(params) + (page_size, offset)
        )
        return {"total": total, "page": page, "page_size": page_size, "items": rows}

    def get_operation(self, operation_id: str) -> Optional[Dict]:
        return self.query_one("SELECT * FROM operation_logs WHERE id=?", (operation_id,))

    def get_operation_items(self, operation_id: str) -> List[Dict]:
        """获取某次操作抓取到的所有数据条目"""
        return self.query(
            """SELECT d.* FROM operation_log_details d
               WHERE d.operation_id=? ORDER BY d.captured_at""",
            (operation_id,)
        )

    def get_data_trail(self, data_type: str, data_id: str) -> List[Dict]:
        """获取某条数据的历史轨迹"""
        return self.query(
            """SELECT o.id, o.mode, o.target_type, o.target_value,
                      o.started_at, o.status, d.action, d.captured_at
               FROM operation_log_details d
               JOIN operation_logs o ON o.id = d.operation_id
               WHERE d.data_type=? AND d.data_id=?
                 AND o.deleted_at IS NULL
               ORDER BY o.started_at DESC""",
            (data_type, data_id)
        )

    def soft_delete_operation(self, operation_id: str) -> None:
        now = datetime.now().isoformat(timespec='seconds')
        self.execute("UPDATE operation_logs SET deleted_at=? WHERE id=?", (now, operation_id))

    def mark_interrupted_on_startup(self) -> int:
        """服务启动时把遗留的 running 操作标记为 interrupted。

        进程被强杀/断电时操作日志收不到 finish_operation，会永久停留在
        "运行中"；启动时统一收尾，避免历史页出现僵尸 running 记录。
        """
        now = datetime.now().isoformat(timespec='seconds')
        conn = self._get_conn()
        cur = conn.execute(
            "UPDATE operation_logs SET status='interrupted', finished_at=?, "
            "error_message='服务重启，未完成任务已中断' WHERE status='running'",
            (now,)
        )
        conn.commit()
        return cur.rowcount

    def get_stats(self) -> Dict:
        """获取统计摘要"""
        today = datetime.now().strftime("%Y-%m-%d")
        row = self.query_one(
            """SELECT COUNT(*) as today_ops,
                      COALESCE(SUM(total_new),0) as today_new
               FROM operation_logs
               WHERE deleted_at IS NULL AND started_at>=?""",
            (today,)
        )
        stats = {}
        stats['today_ops'] = row['today_ops'] if row else 0
        stats['today_new'] = row['today_new'] if row else 0
        return stats


_SQL_IDENTIFIER_RE = re.compile(r'^[a-zA-Z_][a-zA-Z0-9_]*$')


def _validate_ident(*idents: str) -> None:
    """验证 SQL 标识符，防止注入"""
    for ident in idents:
        if not _SQL_IDENTIFIER_RE.match(ident):
            raise ValueError(f"非法 SQL 标识符: {ident}")


def _add_col_if_not_exists(cur: sqlite3.Cursor, table: str, col: str, col_type: str) -> None:
    """幂等地为表追加列"""
    cur.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cur.fetchall()}
    if col not in existing:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
        logger.info(f"为表 {table} 追加溯源字段 {col}")


def shutdown_connections() -> None:
    """模块级退出帮助函数：关闭各实例在当前线程持有的数据库连接。

    线程局部连接只能由持有它的线程关闭；本函数关闭"当前调用线程"在
    HistoryDatabase 各实例中的连接。各工作线程应在退出前自行调用
    HistoryDatabase().close_thread_conn()，服务主线程退出时调用本函数兜底。
    """
    with HistoryDatabase._lock:
        instances = list(HistoryDatabase._instances.values())
    for instance in instances:
        instance.close_thread_conn()
