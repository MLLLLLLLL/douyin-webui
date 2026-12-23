
import os

import csv

import re

import threading

import uuid

from datetime import datetime

from pathlib import Path

from typing import List, Dict, Optional, Callable, TypeVar, Union

from services.collect.database import get_database

from services.collect.logger import logger

from services.collect.field_config import CollectConfig

from services.collect.downloader import timestamp_to_year_month
from services.collect.security import validate_sec_uid

from utils.app_paths import get_runtime_root

T = TypeVar('T')

class StorageManager:

    # 按 (data_dir, table_name) 细粒度锁，避免类级全局锁串行化所有用户的所有表
    _locks: Dict[tuple, threading.RLock] = {}

    _locks_guard = threading.Lock()

    _MAX_LOCKS = 4096

    _ALLOWED_TABLES = {

        "profiles",

        "videos",

        "comments",

        "replies",

    }

    _ALLOWED_ID_FIELDS = {

        "sec_uid",

        "aweme_id",

        "cid",

        "reply_id",

    }

    def __init__(self, sec_uid: str, data_type: str, table_name: str,

                 id_field: str, csv_filename: str):

        self.sec_uid = validate_sec_uid(sec_uid)

        self.data_type = data_type

        self._validate_identifier(table_name, self._ALLOWED_TABLES, "table_name")

        self._validate_identifier(id_field, self._ALLOWED_ID_FIELDS, "id_field")

        self.table_name = table_name

        self.id_field = id_field

        self.csv_filename = csv_filename

        self.db = get_database(sec_uid=sec_uid)

        self.user_manager = CollectConfig()

        csv_root = self.user_manager.get_runtime_csv_root()

        if csv_root:
            # A runtime root may come from a Web API task. Re-validate at the
            # write sink with the same sandbox switch as the Web layer
            # (datas/ sandbox on by default; set DOUYIN_GET_OUTPUT_DIR_SANDBOX=0 to relax).
            from utils.output_dir import output_sandbox_enabled, resolve_output_dir
            base_csv_dir = Path(
                resolve_output_dir(csv_root, sandbox=output_sandbox_enabled())
            )
        else:
            base_csv_dir = get_runtime_root() / 'datas' / 'csv'

        csv_dir_name = self.user_manager.get_runtime_csv_dir_name(self.sec_uid)

        self.data_dir = str((base_csv_dir / csv_dir_name).resolve())

        self.legacy_data_dir = str((base_csv_dir / self.sec_uid).resolve())

        os.makedirs(self.data_dir, exist_ok=True)

        self._csv_cache = {}

        self._db_cache = None

        self._db_cache_norm = {}

        self._placeholder = self.db._get_placeholder()

        self._csv_session_stamp = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

    @staticmethod

    def _validate_identifier(value: str, allowed_values: set[str], label: str) -> None:

        if value not in allowed_values:

            raise ValueError(f"Unsupported {label}: {value}")

    _AWEME_ID_RE = re.compile(r"\d{1,32}")

    @staticmethod

    def _safe_aweme_id(value: object) -> str:
        """Return an aweme_id that is safe to use as a path component.

        aweme_id values arrive from user supplied URLs and editable CSV
        files. They must never be allowed to introduce path separators or
        traversal tokens.
        """
        aweme_id = str(value or "").strip()
        if not StorageManager._AWEME_ID_RE.fullmatch(aweme_id):
            raise ValueError("Invalid aweme_id")
        return aweme_id

    def _get_lock(self) -> threading.RLock:
        """Return the per-(data_dir, table_name) lock for this storage."""
        key = (self.data_dir, self.table_name)
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                if len(self._locks) >= self._MAX_LOCKS:
                    # 淘汰最早插入的锁，防止字典无界增长
                    try:
                        self._locks.pop(next(iter(self._locks)))
                    except StopIteration:
                        pass
                lock = threading.RLock()
                self._locks[key] = lock
            return lock

    def _csv_stem(self) -> str:

        return Path(self.csv_filename).stem

    def _csv_header_labels(self) -> List[str]:

        labels = self.user_manager.get_field_labels(self.data_type)

        return [labels.get(field, field) for field in self.user_manager.get_fields(self.data_type)]

    @staticmethod
    def _csv_safe_value(value: object) -> object:
        """Prevent spreadsheet applications from treating imported text as formulas."""
        if isinstance(value, str) and value.lstrip(" \t\r\n")[:1] in {"=", "+", "-", "@"}:
            return "'" + value
        return value

    def _allowed_update_fields(self) -> set[str]:

        return set(self.user_manager.get_fields(self.data_type))

    def _csv_row_to_internal(self, row: Dict[str, str]) -> Dict[str, str]:

        reverse = self.user_manager.get_reverse_field_labels(self.data_type)

        return {reverse.get(k, k): v for k, v in row.items()}

    def _csv_dir_for_base(self, base_dir: str, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> str:

        if aweme_id:

            aweme_id = self._safe_aweme_id(aweme_id)

            year_month = timestamp_to_year_month(video_timestamp)

            return os.path.join(base_dir, year_month, aweme_id)

        return base_dir

    def _get_csv_dir(self, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> str:

        return self._csv_dir_for_base(self.data_dir, aweme_id, video_timestamp)

    def _list_csv_files(self, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> List[str]:

        if aweme_id:

            aweme_id = self._safe_aweme_id(aweme_id)

        stem = self._csv_stem()

        files: List[str] = []

        seen: set[str] = set()

        csv_dirs = [self._get_csv_dir(aweme_id, video_timestamp)]

        legacy_dir = self._csv_dir_for_base(self.legacy_data_dir, aweme_id, video_timestamp)

        if legacy_dir not in csv_dirs:

            csv_dirs.append(legacy_dir)

        for csv_dir in csv_dirs:

            if not os.path.exists(csv_dir):

                continue

            for path in sorted(Path(csv_dir).glob(f"{stem}_*.csv"), reverse=True):

                resolved = str(path)

                if resolved not in seen:

                    files.append(resolved)

                    seen.add(resolved)

            legacy_path = os.path.join(csv_dir, self.csv_filename)

            if os.path.exists(legacy_path) and legacy_path not in seen:

                files.append(legacy_path)

                seen.add(legacy_path)

        return files

    def _get_csv_path(self, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> str:

        if aweme_id:

            aweme_id = self._safe_aweme_id(aweme_id)

        csv_dir = self._get_csv_dir(aweme_id, video_timestamp)

        return os.path.join(csv_dir, f"{self._csv_stem()}_{self._csv_session_stamp}.csv")

    def _iter_csv_rows(self, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> List[Dict]:

        if aweme_id:

            aweme_id = self._safe_aweme_id(aweme_id)

        rows: List[Dict] = []

        for filepath in self._list_csv_files(aweme_id, video_timestamp):

            try:

                with open(filepath, 'r', newline='', encoding='utf-8-sig') as f:

                    for row in csv.DictReader(f):

                        rows.append(self._csv_row_to_internal(row))

            except Exception as exc:

                logger.warning(f"读取CSV失败 {filepath}: {exc}")

        return rows

    def _iter_video_csv_rows(self) -> List[Dict]:

        if self.data_type == "video":

            return self._iter_csv_rows()

        rows: List[Dict] = []

        reverse = self.user_manager.get_reverse_field_labels("video")

        seen: set[str] = set()

        for base_dir in (self.data_dir, self.legacy_data_dir):

            if not os.path.exists(base_dir):

                continue

            for path in sorted(Path(base_dir).glob("videos_*.csv"), reverse=True):

                resolved = str(path)

                if resolved in seen:

                    continue

                seen.add(resolved)

                try:

                    with open(path, 'r', newline='', encoding='utf-8-sig') as f:

                        for row in csv.DictReader(f):

                            rows.append({reverse.get(k, k): v for k, v in row.items()})

                except Exception as exc:

                    logger.warning(f"读取CSV失败 {path}: {exc}")

            legacy_path = Path(base_dir) / "videos.csv"

            resolved = str(legacy_path)

            if legacy_path.exists() and resolved not in seen:

                seen.add(resolved)

                try:

                    with open(legacy_path, 'r', newline='', encoding='utf-8-sig') as f:

                        for row in csv.DictReader(f):

                            rows.append({reverse.get(k, k): v for k, v in row.items()})

                except Exception as exc:

                    logger.warning(f"读取CSV失败 {legacy_path}: {exc}")

        return rows

    def _get_existing_ids_from_csv(self, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> set:

        if aweme_id:

            aweme_id = self._safe_aweme_id(aweme_id)

        cache_key = aweme_id or '__root__'

        if cache_key not in self._csv_cache:

            self._csv_cache[cache_key] = {row.get(self.id_field) for row in self._iter_csv_rows(aweme_id, video_timestamp)}

        return self._csv_cache[cache_key]

    def _dedupe_items(self, items: List[Dict]) -> List[Dict]:

        seen = set()

        deduped: List[Dict] = []

        for item in items:

            item_id = item.get(self.id_field)

            if item_id in seen:

                continue

            seen.add(item_id)

            deduped.append(item)

        return deduped

    def _get_existing_ids_from_db(self) -> set:

        if self._db_cache is None:

            # 表名和字段名通过 _ALLOWED_TABLES / _ALLOWED_ID_FIELDS 白名单校验，
            # WHERE 值通过 _placeholder + 元组参数化，两者结合防止 SQL 注入
            if self.table_name in ('videos', 'profiles'):

                rows = self.db.query(

                    f"SELECT {self.id_field} FROM {self.table_name} WHERE sec_uid = {self._placeholder}",

                    (self.sec_uid,)

                )

            else:

                rows = self.db.query(

                    f"SELECT t.{self.id_field} FROM {self.table_name} t JOIN videos v ON t.aweme_id = v.aweme_id WHERE v.sec_uid = {self._placeholder}",

                    (self.sec_uid,)

                )

            self._db_cache = {row[self.id_field] for row in rows}

            self._db_cache_norm = {}

        return self._db_cache

    def _normalized_db_cache(self, sample_item: Dict) -> set:
        """按候选 ID 的类型缓存归一化后的已存在集合，避免每次 save 全量重建。"""
        sample_value = sample_item.get(self.id_field) if sample_item else None

        sample_type = type(sample_value)

        if sample_type not in (str, int):

            return self._get_existing_ids_from_db()

        cached = self._db_cache_norm.get(sample_type)

        if cached is None:

            cached = self._normalize_existing_ids(self._get_existing_ids_from_db(), sample_item)

            self._db_cache_norm[sample_type] = cached

        return cached

    def _normalize_id(self, value, sample_type: type):

        if value is None:

            return None

        if sample_type == str:

            return str(value)

        elif sample_type == int:

            if isinstance(value, str):

                text = value.strip()

                try:

                    # 纯数字字符串直接 int()，避免 int(float(19 位 ID)) 丢精度
                    return int(text)

                except (ValueError, TypeError):

                    try:

                        return int(float(text))

                    except (ValueError, TypeError, OverflowError):

                        return value

            if isinstance(value, (int, float)):

                return int(value)

            return value

        return value

    def _normalize_existing_ids(self, existing_ids: set, sample_item: Dict) -> set:

        if not existing_ids or not sample_item:

            return existing_ids

        sample_value = sample_item.get(self.id_field)

        if sample_value is None:

            return existing_ids

        sample_type = type(sample_value)

        if sample_type not in (str, int):

            return existing_ids

        return {self._normalize_id(vid, sample_type) for vid in existing_ids}

    def _add_to_cache(self, item_id: str, aweme_id: str = None, update_db: bool = True):

        cache_key = aweme_id or '__root__'

        if cache_key in self._csv_cache:

            self._csv_cache[cache_key].add(item_id)

        if update_db and self._db_cache is not None:

            self._db_cache.add(item_id)

            for sample_type, normalized in self._db_cache_norm.items():

                if normalized is self._db_cache:

                    continue

                normalized_value = self._normalize_id(item_id, sample_type)

                if normalized_value is not None:

                    normalized.add(normalized_value)

    def _from_source(self, source: str, csv_func: Callable[[], T], db_func: Callable[[], T]) -> T:

        return csv_func() if source == 'csv' else db_func()

    def save(self, items: List[Dict], aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> Dict:
        """保存数据到 CSV 与数据库（双写）。

        一致性取舍说明：
        - CSV 先写、数据库后写，两者没有事务边界；SQLite 无法回滚已写出的
          CSV 文件，故不做复杂回滚。CSV 成功后数据库失败时记录错误，并在
          返回统计的 failed 中如实反映，由调用方（base_service 回调）感知。
        - 保存前统一校验必填 id_field：缺失条目直接跳过并计数，CSV/DB 两侧
          基于同一批合法数据写入，避免"CSV 落盘而 DB 因 KeyError 中断"的
          双写孤儿数据。
        - 统计口径以真实写入结果为准：csv/db 为实际成功条数，csv_ids/db_ids
          为实际写入的 ID 集合（db 侧按 INSERT OR IGNORE 的 rowcount 与插入后
          回查结果计算，而非候选 ID）。failed 为问题条目累计（缺失 id 条数 +
          各存储侧写入异常涉及的条数，两侧同时失败时重复计入）。
        """
        if not items:

            return {'csv': 0, 'db': 0, 'failed': 0, 'csv_ids': set(), 'db_ids': set()}

        with self._get_lock():

            storage = self.user_manager.get_storage_for_type(self.data_type)

            result = {'csv': 0, 'db': 0, 'failed': 0, 'csv_ids': set(), 'db_ids': set()}

            # 统一校验必填 id_field：缺失条目跳过并记录，保证 CSV/DB 两侧
            # 处理的是同一批合法数据
            valid_items = []

            for item in items:

                if item.get(self.id_field):

                    valid_items.append(item)

                else:

                    result['failed'] += 1

                    logger.warning(f"跳过缺少 {self.id_field} 的数据: {item}")

            if not valid_items:

                return result

            if storage.get('csv', True):

                try:

                    result['csv'], result['csv_ids'] = self._save_to_csv(valid_items, aweme_id, video_timestamp)

                except Exception as exc:

                    logger.error(f"CSV保存失败: {exc}")

                    result['failed'] += len(valid_items)

            if storage.get('database', True):

                try:

                    result['db'], result['db_ids'] = self._save_to_db(valid_items)

                except Exception as exc:

                    # CSV 可能已落盘而数据库写入失败：记录错误并在统计中如实
                    # 反映失败数（不做回滚，SQLite 无法回滚已写出的 CSV 文件）
                    logger.error(f"数据库保存失败: {exc}")

                    result['failed'] += len(valid_items)

            return result

    def _save_to_csv(self, items: List[Dict], aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> tuple:

        filepath = self._get_csv_path(aweme_id, video_timestamp)

        os.makedirs(os.path.dirname(filepath), exist_ok=True)

        fields = self.user_manager.get_fields(self.data_type)

        sample_item = items[0] if items else None

        existing_ids = self._normalize_existing_ids(

            self._get_existing_ids_from_csv(aweme_id, video_timestamp), sample_item

        )

        candidate_items = self._dedupe_items(items)

        new_items = [item for item in candidate_items if item.get(self.id_field) not in existing_ids]

        if not new_items:

            return 0, set()

        needs_header = not os.path.exists(filepath) or os.path.getsize(filepath) == 0

        with open(filepath, 'a', newline='', encoding='utf-8-sig') as f:

            writer = csv.writer(f)

            if needs_header:

                writer.writerow(self._csv_header_labels())

            for item in new_items:

                writer.writerow([self._csv_safe_value(item.get(field, '')) for field in fields])

        for item in new_items:

            self._add_to_cache(item.get(self.id_field), aweme_id, update_db=False)

        logger.info(f"保存 {len(new_items)} 条新数据到 {filepath}")

        return len(new_items), {item.get(self.id_field) for item in new_items}

    def _save_to_db(self, items: List[Dict]) -> tuple:
        sample_item = items[0] if items else None
        candidate_items = self._dedupe_items(items)
        fields = self.user_manager.get_fields(self.data_type)
        if self.data_type in ('video', 'profile'):
            fields = fields + ['sec_uid']
        if self.table_name == 'profiles':
            # 用户资料每次采集都要刷新（粉丝数 / 签名 / 头像会变）：不走"已存在则
            # 跳过 + INSERT OR IGNORE"，按 sec_uid upsert。返回口径：count 为写入/刷新
            # 的行数，ids 为本批全部 sec_uid（ProfileService 的 new 即"本次已刷新"）
            filtered_items = [{k: v for k, v in item.items() if k in fields} for item in candidate_items]
            count = self.db.upsert_many(self.table_name, filtered_items, self.id_field)
            for item in candidate_items:
                self._add_to_cache(item.get(self.id_field))
            logger.info(f"写入/刷新 {count} 条数据到数据库表 {self.table_name}")
            return count, {item.get(self.id_field) for item in candidate_items}
        # 已存在 ID = 用户维度缓存 ∪ 本批候选 ID 的直接回查。
        # 缓存按候选类型预先归一化，避免每次 save 复制/重建全量集合；直接回查
        # 只覆盖候选 ID，保证作品链接目标（不写 videos 表）也能精确判重。
        candidate_ids = [item.get(self.id_field) for item in candidate_items]
        cache_existing = self._normalized_db_cache(sample_item)
        batch_existing = self._normalize_existing_ids(
            self.db.get_existing_ids(self.table_name, self.id_field, candidate_ids),
            sample_item,
        )
        pre_existing = {value for value in candidate_ids if value in cache_existing or value in batch_existing}
        new_items = [item for item in candidate_items if item.get(self.id_field) not in pre_existing]
        if new_items:
            filtered_items = [{k: v for k, v in item.items() if k in fields} for item in new_items]
            count = self.db.insert_many(self.table_name, filtered_items)
            for item in new_items:
                self._add_to_cache(item.get(self.id_field))
            logger.info(f"保存 {count} 条新数据到数据库表 {self.table_name}")
            # 统计以真实插入结果为准：count 为 INSERT OR IGNORE 的 rowcount
            # （实际插入行数）；实际插入的 ID = 插入后回查候选 ID 减去本批开始前
            # 已存在的候选（不复制全量缓存）
            inserted_ids = set()
            if count > 0:
                inserted_norm = self._normalize_existing_ids(
                    self.db.get_existing_ids(self.table_name, self.id_field, [item.get(self.id_field) for item in new_items]),
                    sample_item,
                )
                inserted_ids = {value for value in inserted_norm if value not in pre_existing}
            return count, inserted_ids
        return 0, set()

    def load(self, source: str = None, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> List[Dict]:

        if source == 'csv':

            return self._load_from_csv(aweme_id, video_timestamp)

        elif source == 'db':

            return self._load_from_db()

        storage = self.user_manager.get_storage_for_type(self.data_type)

        if storage.get('csv', True):

            return self._load_from_csv(aweme_id, video_timestamp)

        return self._load_from_db()

    def _load_from_csv(self, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> List[Dict]:

        return self._iter_csv_rows(aweme_id, video_timestamp)

    def _load_from_db(self) -> List[Dict]:

        # 表名和字段名通过 _ALLOWED_TABLES / _ALLOWED_ID_FIELDS 白名单校验，
        # WHERE 值通过 _placeholder + 元组参数化，两者结合防止 SQL 注入
        if self.table_name in ('videos', 'profiles'):

            return self.db.query(

                f"SELECT * FROM {self.table_name} WHERE sec_uid = {self._placeholder}",

                (self.sec_uid,)

            )

        else:

            return self.db.query(

                f"SELECT t.* FROM {self.table_name} t JOIN videos v ON t.aweme_id = v.aweme_id WHERE v.sec_uid = {self._placeholder}",

                (self.sec_uid,)

            )

    def update_urls(self, updates: Dict[str, Dict], aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> int:

        if not updates:

            return 0

        storage = self.user_manager.get_storage_for_type(self.data_type)

        # 与 save() 共用同一把 per-(data_dir, table_name) 锁：CSV 追加写与
        # 整文件替换必须互斥，否则并发任务可能把新数据追加到已被替换的
        # 旧文件上导致更新丢失，读取侧也可能读到替换中间态。_get_lock
        # 返回 RLock，持锁期间调用 save() 等不会死锁。
        with self._get_lock():

            total_updated = 0

            if storage.get('csv', True):

                csv_updated = self._update_csv_urls(updates, aweme_id, video_timestamp)

                if csv_updated < 0:

                    logger.error("CSV链接更新失败，跳过本次更新")

                    return -1

                total_updated += csv_updated

            if storage.get('database', True):

                total_updated += self._update_db_urls(updates)

            return total_updated

    def _update_csv_urls(self, updates: Dict, aweme_id: str = None, video_timestamp: Union[int, float, None] = None) -> int:

        tmp_path = None

        try:

            if aweme_id:

                aweme_id = self._safe_aweme_id(aweme_id)

            updated_count = 0

            field_order = self.user_manager.get_fields(self.data_type)

            label_map = self.user_manager.get_field_labels(self.data_type)

            files = self._list_csv_files(aweme_id, video_timestamp)

            if not files:

                logger.warning("CSV文件不存在")

                return 0

            for filepath in files:

                rows = []

                file_updated = 0

                with open(filepath, 'r', newline='', encoding='utf-8-sig') as f:

                    for row in csv.DictReader(f):

                        internal_row = self._csv_row_to_internal(row)

                        item_id = internal_row.get(self.id_field)

                        if item_id in updates:

                            for field, new_value in updates[item_id].items():

                                if field in internal_row and new_value:

                                    internal_row[field] = new_value

                            file_updated += 1

                        rows.append(internal_row)

                if file_updated > 0:

                    # 先写同目录 .tmp 再 os.replace 原子替换，避免中途崩溃丢整文件
                    tmp_path = filepath + '.tmp'

                    with open(tmp_path, 'w', newline='', encoding='utf-8-sig') as f:

                        writer = csv.writer(f)

                        writer.writerow([label_map.get(field, field) for field in field_order])

                        for row in rows:

                            writer.writerow([self._csv_safe_value(row.get(field, '')) for field in field_order])

                    os.replace(tmp_path, filepath)

                    tmp_path = None

                    updated_count += file_updated

            if updated_count > 0:

                logger.info(f"更新CSV成功: {updated_count} 条记录")

            return updated_count

        except Exception as e:

            logger.error(f"更新CSV失败: {e}")

            if tmp_path and os.path.exists(tmp_path):

                try:

                    os.remove(tmp_path)

                except OSError:

                    pass

            return -1

    def _update_db_urls(self, updates: Dict) -> int:

        if not updates:

            return 0

        updated_count = 0

        errors = []

        with self.db.transaction() as cur:

            for item_id, update in updates.items():

                set_clauses = []

                values = []

                allowed_fields = self._allowed_update_fields()

                for field, new_value in update.items():

                    if field not in allowed_fields:

                        logger.warning(f"跳过不支持的更新字段: {field}")

                        continue

                    if new_value:
                        # 字段名通过 _allowed_update_fields() 校验，值通过 _placeholder 参数化
                        set_clauses.append(f"{field} = {self._placeholder}")

                        values.append(new_value)

                if set_clauses:

                    values.append(item_id)
                    # 字段名通过 _allowed_update_fields() 校验，值通过 _placeholder 参数化
                    sql = f"UPDATE {self.table_name} SET {', '.join(set_clauses)} WHERE {self.id_field} = {self._placeholder}"

                    try:

                        cur.execute(sql, tuple(values))

                        # 按 rowcount 累加，未命中（rowcount=0）不计入更新数
                        updated_count += max(cur.rowcount or 0, 0)

                    except Exception as e:

                        errors.append((item_id, str(e)))

            if errors:

                logger.warning(f"批量更新中有 {len(errors)} 条失败")

                for item_id, err in errors[:5]:

                    logger.error(f"  [{item_id}]: {err}")

        if updated_count > 0:

            logger.info(f"更新数据库成功: {updated_count} 条记录")

        return updated_count

    def get_video_ids(self, source: str, limit: int = 0) -> List[str]:

        ids = self._from_source(source, self._get_video_ids_from_csv, self._get_video_ids_from_db)

        return ids[-limit:] if limit > 0 else ids

    def _get_video_ids_from_csv(self) -> List[str]:

        ids = []

        seen = set()

        for row in self._iter_video_csv_rows():

            aweme_id = row.get('aweme_id')

            if aweme_id and aweme_id not in seen:

                seen.add(aweme_id)

                ids.append(aweme_id)

        return ids

    def _get_video_ids_from_db(self) -> List[str]:
        # 表名和字段名通过白名单校验，WHERE 值通过 _placeholder 参数化
        rows = self.db.query(

            f"SELECT DISTINCT aweme_id FROM videos WHERE sec_uid = {self._placeholder}",

            (self.sec_uid,)

        )

        return [row['aweme_id'] for row in rows if row['aweme_id']]

    def get_video_timestamps(self, source: str) -> Dict[str, int]:

        return self._from_source(source, 

            self._get_video_timestamps_from_csv, 

            self._get_video_timestamps_from_db)

    def _get_video_timestamps_from_csv(self) -> Dict[str, int]:

        timestamps = {}

        for row in self._iter_video_csv_rows():

            aweme_id = row.get('aweme_id')

            create_time = row.get('create_time', '0') or '0'

            if aweme_id:

                try:

                    timestamps[aweme_id] = int(create_time)

                except Exception:

                    timestamps[aweme_id] = 0

        return timestamps

    def _get_video_timestamps_from_db(self) -> Dict[str, int]:
        # 表名和字段名通过白名单校验，WHERE 值通过 _placeholder 参数化
        rows = self.db.query(

            f"SELECT aweme_id, create_time FROM videos WHERE sec_uid = {self._placeholder}",

            (self.sec_uid,)

        )

        return {row['aweme_id']: row['create_time'] or 0 for row in rows if row['aweme_id']}

    def get_comment_ids(self, source: str, limit: int = 0, video_limit: int = 0,
                        aweme_ids: Optional[List[str]] = None) -> List[Dict]:
        """返回有回复（reply_comment_total > 0）的评论 ID 列表。

        aweme_ids 不为 None 时只按这些作品筛选，且不依赖 videos 表 / videos_*.csv：
        作品链接目标（orchestrator._collect_one_work）只写 comments 不写 videos，
        旧实现 JOIN videos 永远为空，导致回复采集恒为 0。显式空列表返回 []；
        aweme_ids 优先于 video_limit。
        """
        if aweme_ids is not None:
            scoped = [str(item) for item in aweme_ids if str(item or "").strip()]
            if not scoped:
                return []
            comments = self._from_source(
                source,
                lambda: self._get_comment_ids_from_csv(scoped),
                lambda: self._get_comment_ids_from_db(scoped),
            )
        elif video_limit > 0:
            video_ids = self.get_video_ids(source, video_limit)
            comments = self._from_source(source, self._get_comment_ids_from_csv, self._get_comment_ids_from_db)
            comments = [c for c in comments if c['aweme_id'] in video_ids]
        else:
            comments = self._from_source(source, self._get_comment_ids_from_csv, self._get_comment_ids_from_db)
        return comments[-limit:] if limit > 0 else comments

    def _get_comment_ids_from_csv(self, aweme_ids: Optional[List[str]] = None) -> List[Dict]:
        comments = []
        video_timestamps = self._get_video_timestamps_from_csv()
        # 指定作品时直接按作品目录读评论 CSV（没有 videos_*.csv 也能命中）；
        # 发布时间未知的作品落在 unknown/<aweme_id>/ 目录
        target_ids = list(aweme_ids) if aweme_ids is not None else self._get_video_ids_from_csv()
        for aweme_id in target_ids:
            for row in self._iter_csv_rows(aweme_id, video_timestamps.get(aweme_id)):
                reply_comment_total = row.get('reply_comment_total', '0') or '0'
                try:
                    total = int(reply_comment_total)
                except Exception:
                    total = 0
                if row.get('cid') and total > 0:
                    comments.append({'cid': row['cid'], 'aweme_id': aweme_id})
        return comments

    def _get_comment_ids_from_db(self, aweme_ids: Optional[List[str]] = None) -> List[Dict]:
        # 表名和字段名通过白名单校验，WHERE 值通过 _placeholder 参数化
        if aweme_ids is not None:
            # 直查 comments 表，不 JOIN videos；IN 列表按 500 一批（与 get_existing_ids 一致）
            rows: List[Dict] = []
            batch_size = 500
            for start in range(0, len(aweme_ids), batch_size):
                batch = list(aweme_ids[start:start + batch_size])
                placeholders = ', '.join([self._placeholder] * len(batch))
                rows.extend(self.db.query(
                    f"SELECT DISTINCT cid, aweme_id FROM comments WHERE aweme_id IN ({placeholders}) AND reply_comment_total > 0",
                    tuple(batch),
                ))
        else:
            rows = self.db.query(
                f"SELECT DISTINCT c.cid, c.aweme_id FROM comments c JOIN videos v ON c.aweme_id = v.aweme_id WHERE v.sec_uid = {self._placeholder} AND c.reply_comment_total > 0",
                (self.sec_uid,)
            )
        return [{'cid': row['cid'], 'aweme_id': row['aweme_id']} for row in rows]

