
import sqlite3

import os

import threading

from abc import ABC, abstractmethod

from contextlib import contextmanager

from queue import Queue, Empty

from typing import Optional, List, Dict, Tuple, Any, Set, Generator

from services.collect.logger import logger

from services.collect.security import path_under, validate_sec_uid

from utils.app_paths import get_runtime_root

_ALLOWED_TABLES = frozenset({

    "profiles",

    "videos",

    "comments",

    "replies",

})

_ALLOWED_ID_FIELDS = frozenset({

    "sec_uid",

    "aweme_id",

    "cid",

    "reply_id",

})

class BaseDatabase(ABC):

    _instances: Dict[str, 'BaseDatabase'] = {}

    _lock = threading.Lock()

    _pool: Queue

    _max_connections: int

    _created_connections: int

    _connection_lock: threading.Lock

    @abstractmethod

    def insert_many(self, table: str, data: List[Dict]) -> int:

        pass

    @abstractmethod

    def close(self) -> None:

        pass

    @abstractmethod

    def _create_connection(self) -> Any:

        pass

    @abstractmethod

    def _validate_connection(self, conn: Any) -> bool:

        pass

    def _get_connection(self, timeout: float = 5.0) -> Optional[Any]:
        try:
            conn = self._pool.get_nowait()
        except Empty:
            # 池为空：未达上限时立即新建连接，而不是先阻塞 timeout（原实现每次
            # 池空都要等满 5 秒才创建，进程冷启动首连 / 并发取连接都会卡 5 秒）
            conn = self._create_new_connection()
            if conn is not None:
                return conn
            # 已达上限：等待其他使用者归还连接
            try:
                conn = self._pool.get(block=True, timeout=timeout)
            except Empty:
                return self._create_new_connection()
        if self._validate_connection(conn):
            return conn
        with self._connection_lock:
            self._created_connections -= 1
        return self._create_new_connection()

    def _create_new_connection(self) -> Optional[Any]:

        with self._connection_lock:

            if self._created_connections < self._max_connections:

                self._created_connections += 1

                try:

                    return self._create_connection()

                except Exception:

                    self._created_connections -= 1

                    raise

        return None

    def _release_connection(self, conn: Any) -> None:

        try:

            self._pool.put_nowait(conn)

        except Exception:

            self._safe_close(conn)

    def _safe_close(self, conn: Any) -> None:

        try:

            conn.close()

        except Exception:

            pass

        with self._connection_lock:

            self._created_connections = max(0, self._created_connections - 1)

    @contextmanager

    def cursor(self, autocommit: bool = True) -> Generator:

        conn = None

        cur = None

        try:

            conn = self._get_connection()

            if not conn:

                raise RuntimeError("数据库连接池已满")

            cur = conn.cursor()

            yield cur

            if autocommit:

                conn.commit()

        except Exception as e:

            if conn:

                try:

                    conn.rollback()

                except Exception:

                    pass

            raise e

        finally:

            if cur:

                try:

                    cur.close()

                except Exception:

                    pass

            if conn:

                self._release_connection(conn)

    @contextmanager

    def transaction(self) -> Generator:

        conn = None

        cur = None

        try:

            conn = self._get_connection()

            if not conn:

                raise RuntimeError("数据库连接池已满")

            cur = conn.cursor()

            yield cur

            conn.commit()

        except Exception as e:

            if conn:

                try:

                    conn.rollback()

                except Exception:

                    pass

            raise e

        finally:

            if cur:

                try:

                    cur.close()

                except Exception:

                    pass

            if conn:

                self._release_connection(conn)

    def get_existing_ids(self, table: str, id_field: str, ids: List[str]) -> Set[str]:

        if table not in _ALLOWED_TABLES:

            raise ValueError(f"不允许的表名: {table}")

        if id_field not in _ALLOWED_ID_FIELDS:

            raise ValueError(f"不允许的ID字段: {id_field}")

        if not ids:

            return set()

        result = set()

        batch_size = 500

        placeholder = self._get_placeholder()

        for i in range(0, len(ids), batch_size):

            batch = ids[i:i + batch_size]

            placeholders = ', '.join([placeholder] * len(batch))

            sql = f"SELECT {id_field} FROM {table} WHERE {id_field} IN ({placeholders})"

            rows = self.query(sql, tuple(batch))

            result.update(row[id_field] for row in rows)

        return result

    def upsert_many(self, table: str, data: List[Dict], conflict_field: str) -> int:
        """按唯一列 upsert：已存在则用新值覆盖其余列。子类按方言实现。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现 upsert_many")

    @abstractmethod

    def _get_placeholder(self) -> str:

        pass

    @abstractmethod

    def _fetch_all_as_dict(self, cur) -> List[Dict]:

        pass

    @abstractmethod

    def _fetch_one_as_dict(self, cur) -> Optional[Dict]:

        pass

    def execute(self, sql: str, params: Tuple = None) -> int:

        with self.cursor() as cur:

            cur.execute(sql, params or ())

            return cur.rowcount

    def query(self, sql: str, params: Tuple = None) -> List[Dict]:

        with self.cursor() as cur:

            cur.execute(sql, params or ())

            return self._fetch_all_as_dict(cur)

    def query_one(self, sql: str, params: Tuple = None) -> Optional[Dict]:

        with self.cursor() as cur:

            cur.execute(sql, params or ())

            return self._fetch_one_as_dict(cur)

    def __del__(self):

        try:

            self.close()

        except Exception:

            pass

    def _close_pool(self) -> None:

        while True:

            try:

                conn = self._pool.get_nowait()

                self._safe_close(conn)

            except Empty:

                break

        with self._connection_lock:

            self._created_connections = 0

class SQLiteDatabase(BaseDatabase):

    db_path: str

    _initialized: bool = False

    def __new__(cls, db_path: str = None, sec_uid: str = None) -> 'SQLiteDatabase':

        runtime_root = get_runtime_root()

        if sec_uid and not db_path:

            safe_sec_uid = validate_sec_uid(sec_uid)

            db_path = str(path_under(runtime_root / 'datas' / 'sqlite', f'{safe_sec_uid}.db'))

        if db_path is None:

            db_path = str((runtime_root / 'datas' / 'sqlite' / 'douyin.db').resolve())

        with cls._lock:

            if db_path not in cls._instances:

                instance = super().__new__(cls)

                instance.db_path = db_path

                instance._pool = Queue(maxsize=5)

                instance._max_connections = 5

                instance._created_connections = 0

                instance._connection_lock = threading.Lock()

                instance._init_lock = threading.Lock()

                instance._initialized = False

                cls._instances[db_path] = instance

        return cls._instances[db_path]

    def __init__(self, db_path: str = None, sec_uid: str = None):

        if self._initialized:

            return

        with self._init_lock:

            # 双重检查：等待锁期间其他线程可能已完成初始化
            if self._initialized:

                return

            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)

            # 仅在迁移（建表）成功后才置位：首次 DDL 因锁/权限/磁盘失败时
            # 不标记为已初始化，后续实例/调用可重试（P2 修复）；
            # _init_lock 保证多线程并发首次初始化时只执行一次建表
            self._init_tables()

            self._initialized = True

    def _create_connection(self) -> sqlite3.Connection:

        conn = sqlite3.connect(self.db_path, check_same_thread=False)

        conn.row_factory = sqlite3.Row

        conn.execute("PRAGMA journal_mode=WAL")

        conn.execute("PRAGMA synchronous=NORMAL")

        conn.execute("PRAGMA cache_size=-64000")

        conn.execute("PRAGMA busy_timeout=5000")

        return conn

    def _validate_connection(self, conn: sqlite3.Connection) -> bool:

        try:

            conn.execute("SELECT 1")

            return True

        except sqlite3.Error:

            return False

    def _get_placeholder(self) -> str:

        return '?'

    def _fetch_all_as_dict(self, cur) -> List[Dict]:

        return [dict(row) for row in cur.fetchall()]

    def _fetch_one_as_dict(self, cur) -> Optional[Dict]:

        row = cur.fetchone()

        return dict(row) if row else None

    def insert_many(self, table: str, data: List[Dict]) -> int:

        if table not in _ALLOWED_TABLES:

            raise ValueError(f"不允许的表名: {table}")

        if not data:

            return 0

        columns = list(data[0].keys())

        quoted_columns = ', '.join([f'`{col}`' for col in columns])

        placeholders = ', '.join(['?'] * len(columns))

        sql = f"INSERT OR IGNORE INTO {table} ({quoted_columns}) VALUES ({placeholders})"

        values_list = [[row.get(col) for col in columns] for row in data]

        with self.cursor() as cur:

            cur.executemany(sql, values_list)

            return cur.rowcount

    def upsert_many(self, table: str, data: List[Dict], conflict_field: str) -> int:
        """INSERT ... ON CONFLICT(conflict_field) DO UPDATE：用于 profiles 每次采集刷新。

        表名 / 冲突列走白名单；数据列来自 StorageManager 按 get_fields 过滤后的键，
        与 insert_many 同一信任级别。返回 rowcount（插入 + 更新的行数）。
        """
        if table not in _ALLOWED_TABLES:
            raise ValueError(f"不允许的表名: {table}")
        if conflict_field not in _ALLOWED_ID_FIELDS:
            raise ValueError(f"不允许的ID字段: {conflict_field}")
        if not data:
            return 0
        columns = list(data[0].keys())
        if conflict_field not in columns:
            raise ValueError(f"数据缺少冲突列: {conflict_field}")
        quoted_columns = ', '.join([f'`{col}`' for col in columns])
        placeholders = ', '.join(['?'] * len(columns))
        update_columns = [col for col in columns if col != conflict_field]
        if update_columns:
            set_clause = ', '.join([f'`{col}` = excluded.`{col}`' for col in update_columns])
            conflict_clause = f"ON CONFLICT(`{conflict_field}`) DO UPDATE SET {set_clause}"
        else:
            conflict_clause = f"ON CONFLICT(`{conflict_field}`) DO NOTHING"
        sql = f"INSERT INTO {table} ({quoted_columns}) VALUES ({placeholders}) {conflict_clause}"
        values_list = [[row.get(col) for col in columns] for row in data]
        with self.cursor() as cur:
            cur.executemany(sql, values_list)
            return cur.rowcount

    def _init_tables(self) -> None:

        with self.cursor() as cur:

            cur.executescript("""
                CREATE TABLE IF NOT EXISTS profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sec_uid VARCHAR(100) UNIQUE NOT NULL,
                    nickname TEXT,
                    user_unique_id TEXT,
                    signature TEXT,
                    following_count INTEGER DEFAULT 0,
                    follower_count INTEGER DEFAULT 0,
                    total_favorited INTEGER DEFAULT 0,
                    aweme_count INTEGER DEFAULT 0,
                    user_age INTEGER DEFAULT 0,
                    gender TEXT,
                    avatar TEXT,
                    ip_location TEXT,
                    source_target TEXT,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS videos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category_id INTEGER DEFAULT 2,
                    aweme_id BIGINT UNIQUE NOT NULL,
                    desc TEXT,
                    create_time INTEGER,
                    images TEXT,
                    video TEXT,
                    thumb TEXT,
                    sec_uid VARCHAR(100),
                    source_target TEXT,
                    output_tag TEXT
                );
                
                CREATE TABLE IF NOT EXISTS comments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    aweme_id BIGINT NOT NULL,
                    cid BIGINT UNIQUE NOT NULL,
                    text TEXT,
                    image_list TEXT,
                    digg_count INTEGER DEFAULT 0,
                    create_time INTEGER,
                    user_nickname VARCHAR(50),
                    user_unique_id VARCHAR(50),
                    user_avatar TEXT,
                    sticker TEXT,
                    reply_comment_total INTEGER DEFAULT 0,
                    ip_label VARCHAR(10),
                    source_target TEXT,
                    output_tag TEXT
                );
                
                CREATE TABLE IF NOT EXISTS replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    aweme_id BIGINT NOT NULL,
                    cid BIGINT UNIQUE NOT NULL,
                    comment_id BIGINT DEFAULT 0,
                    reply_id BIGINT NOT NULL,
                    reply_to_reply_id BIGINT DEFAULT 0,
                    text TEXT,
                    image_list TEXT,
                    digg_count INTEGER DEFAULT 0,
                    create_time INTEGER,
                    user_nickname VARCHAR(50),
                    user_unique_id VARCHAR(50),
                    user_avatar TEXT,
                    sticker TEXT,
                    reply_to_username VARCHAR(50),
                    ip_label VARCHAR(10),
                    source_target TEXT,
                    output_tag TEXT
                );
                
                CREATE INDEX IF NOT EXISTS idx_profiles_sec_uid ON profiles(sec_uid);
                CREATE INDEX IF NOT EXISTS idx_videos_user ON videos(sec_uid);
                CREATE INDEX IF NOT EXISTS idx_videos_time ON videos(create_time);
                CREATE INDEX IF NOT EXISTS idx_comments_aweme ON comments(aweme_id);
                CREATE INDEX IF NOT EXISTS idx_comments_time ON comments(create_time);
                CREATE INDEX IF NOT EXISTS idx_replies_reply ON replies(reply_id);
                CREATE INDEX IF NOT EXISTS idx_replies_cid ON replies(cid);
                CREATE INDEX IF NOT EXISTS idx_replies_aweme ON replies(aweme_id);
                CREATE INDEX IF NOT EXISTS idx_replies_time ON replies(create_time); 
            """)

        # 存量库补列：replies.comment_id（所属评论ID，用于导出楼层树；旧数据为 0）
        try:
            cols = self.query("PRAGMA table_info(replies)")
            if not any(str(c.get("name")) == "comment_id" for c in cols):
                self.execute("ALTER TABLE replies ADD COLUMN comment_id BIGINT DEFAULT 0")
                logger.info("已为 replies 表补充 comment_id 列")
        except Exception as exc:
            logger.warning(f"replies 表补列失败: {exc}")

        # 确保历史记录相关的表也存在
        try:
            from services.history_db import HistoryDatabase
            HistoryDatabase().ensure_tables()
        except Exception:
            logger.warning("历史记录表初始化失败（可能是纯 SQLite 环境）")

        logger.info(f"SQLite数据库初始化完成: {self.db_path}")

    def close(self) -> None:
        """关闭整个连接池（仅由数据库实例的拥有方在进程退出时调用）。

        实例是进程级单例，业务代码（查询/写入）只借还连接、不应调用本方法；
        否则会销毁池内全部连接，干扰其他并发任务的连接复用。
        """

        self._close_pool()

        logger.info(f"SQLite连接已关闭: {self.db_path}")

def get_database(sec_uid: str = None, db_type: str = None, **kwargs) -> BaseDatabase:
    """返回采集数据数据库（SQLite）。

    ``db_type`` 仅为兼容既有调用签名保留；传入除 ``None``/``"sqlite"`` 以外的值
    会明确报错，避免静默把数据写入非预期库。
    """

    if db_type not in (None, 'sqlite'):

        raise ValueError(f"不支持的数据库类型: {db_type}")

    runtime_root = get_runtime_root()

    if 'db_path' not in kwargs or kwargs.get('db_path') is None:

        kwargs['db_path'] = str((runtime_root / 'datas' / 'sqlite' / 'douyin.db').resolve())

    sqlite_kwargs = {k: v for k, v in kwargs.items() if k in ['db_path', 'sec_uid']}

    return SQLiteDatabase(sec_uid=sec_uid, **sqlite_kwargs)
