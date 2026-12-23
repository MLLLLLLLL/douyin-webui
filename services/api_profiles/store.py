"""API Profile 元数据/凭证的原子存储。"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from utils.app_paths import get_runtime_root

from .models import ApiProfile, ProfileValidationError

SCHEMA_VERSION = 1


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


class ApiProfileStore:
    def __init__(self, root: Path | None = None):
        runtime_root = root or get_runtime_root()
        self.config_path = runtime_root / "datas" / "config" / "api_profiles.json"
        self.secrets_path = runtime_root / "datas" / "secrets" / "api_profiles.json"
        self._lock = threading.RLock()

    def _backup_corrupt(self, path: Path) -> None:
        if not path.exists():
            return
        backup = path.with_name(f"{path.name}.bak-{int(time.time())}")
        try:
            path.replace(backup)
        except OSError:
            pass

    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists():
            return dict(default)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("root must be object")
            return value
        except ValueError:
            # 仅 JSON 解析/结构错误视为配置损坏：隔离备份后返回默认值
            self._backup_corrupt(path)
            return dict(default)
        except OSError:
            # 权限/磁盘等 I/O 错误不是配置损坏：不备份原文件，向上抛出
            raise

    def _atomic_write(self, path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temp.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
            try:
                from cookie.get_douyin_cookie import restrict_private_path

                restrict_private_path(path.parent, directory=True)
                restrict_private_path(path)
            except Exception:
                pass
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def read(self) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._lock:
            metadata = self._read_json(self.config_path, {
                "schema_version": SCHEMA_VERSION, "migration_version": 0,
                "defaults": {}, "profiles": [],
            })
            secrets = self._read_json(self.secrets_path, {
                "schema_version": SCHEMA_VERSION, "credentials": {},
            })
            metadata.setdefault("profiles", [])
            metadata.setdefault("defaults", {})
            metadata.setdefault("migration_version", 0)
            secrets.setdefault("credentials", {})
            return metadata, secrets

    def _restore_bytes(self, path: Path, previous: bytes | None) -> None:
        """把文件恢复到写入前的字节内容（previous 为 None 表示原文件不存在）。"""
        try:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                restore = path.with_name(f".{path.name}.rollback.tmp")
                restore.write_bytes(previous)
                os.replace(restore, path)
        except OSError:
            pass

    def save(self, metadata: dict[str, Any], secrets: dict[str, Any]) -> None:
        with self._lock:
            metadata["schema_version"] = SCHEMA_VERSION
            secrets["schema_version"] = SCHEMA_VERSION
            # 凭证先行、索引后行：每个文件内部仍是「临时文件 + os.replace」原子替换；
            # 即使进程在两次写入之间崩溃，metadata（引用凭证的“索引”）只会停留在
            # 旧版（与旧凭证一致）或新版（新凭证已就位），不会出现新索引引用缺失
            # 凭证的损坏态；任一文件写入失败则双向回滚，保持两文件内容一致。
            previous_secrets = self.secrets_path.read_bytes() if self.secrets_path.exists() else None
            previous_metadata = self.config_path.read_bytes() if self.config_path.exists() else None
            self._atomic_write(self.secrets_path, secrets)
            try:
                self._atomic_write(self.config_path, metadata)
            except Exception:
                self._restore_bytes(self.secrets_path, previous_secrets)
                self._restore_bytes(self.config_path, previous_metadata)
                raise

    def list_profiles(self) -> list[ApiProfile]:
        metadata, _ = self.read()
        profiles: list[ApiProfile] = []
        for raw in metadata.get("profiles", []):
            try:
                profiles.append(ApiProfile.from_dict(raw))
            except (TypeError, ValueError, KeyError):
                continue
        return profiles

    def get_profile(self, profile_id: str) -> ApiProfile | None:
        return next((item for item in self.list_profiles() if item.profile_id == profile_id), None)

    def get_credentials(self, profile_id: str) -> dict[str, str]:
        _, secrets = self.read()
        value = secrets.get("credentials", {}).get(profile_id, {})
        return {str(k): str(v) for k, v in value.items() if isinstance(v, (str, int, float))}

    def upsert(self, profile: ApiProfile, credentials: dict[str, str], *, is_new: bool = False) -> ApiProfile:
        profile = profile.normalized()
        with self._lock:
            metadata, secrets = self.read()
            rows = list(metadata.get("profiles", []))
            existing = next((row for row in rows if row.get("profile_id") == profile.profile_id), None)
            if is_new and existing is not None:
                raise ProfileValidationError("Profile ID 已存在")
            if not profile.created_at:
                profile.created_at = _now()
            profile.updated_at = _now()
            encoded = profile.to_dict()
            if existing is None:
                rows.append(encoded)
            else:
                rows[rows.index(existing)] = encoded
            metadata["profiles"] = rows
            secrets.setdefault("credentials", {})[profile.profile_id] = {
                str(k): str(v).strip() for k, v in credentials.items() if str(v).strip()
            }
            self.save(metadata, secrets)
            return profile

    def delete(self, profile_id: str) -> None:
        with self._lock:
            metadata, secrets = self.read()
            metadata["profiles"] = [row for row in metadata.get("profiles", []) if row.get("profile_id") != profile_id]
            metadata["defaults"] = {
                key: value for key, value in metadata.get("defaults", {}).items()
                if value != profile_id and not str(value).startswith(profile_id + ":")
            }
            secrets.setdefault("credentials", {}).pop(profile_id, None)
            self.save(metadata, secrets)

    def purge_profiles(self, predicate) -> list[str]:
        """按原始 JSON 行删除 Profile（含凭证与默认路由），返回被删除的 profile_id。

        不经过 ``ApiProfile.from_dict``，因此可以清理已被数据契约拒绝的历史协议
        （如讯飞 ``iflytek_ws``）；无匹配时不写盘。
        """
        with self._lock:
            metadata, secrets = self.read()
            rows = [row for row in metadata.get("profiles", []) if isinstance(row, dict)]
            removed = [str(row.get("profile_id", "")) for row in rows if predicate(row)]
            if not removed:
                return []
            removed_set = set(removed)
            metadata["profiles"] = [row for row in rows if str(row.get("profile_id", "")) not in removed_set]
            metadata["defaults"] = {
                key: value for key, value in metadata.get("defaults", {}).items()
                if str(value).partition(":")[0] not in removed_set
            }
            credentials = secrets.setdefault("credentials", {})
            for profile_id in removed:
                credentials.pop(profile_id, None)
            self.save(metadata, secrets)
            return removed

    def set_default(self, capability: str, profile_id: str, model_id: str = "") -> None:
        with self._lock:
            metadata, secrets = self.read()
            metadata.setdefault("defaults", {})[capability] = f"{profile_id}:{model_id}" if model_id else profile_id
            self.save(metadata, secrets)

    def defaults(self) -> dict[str, str]:
        metadata, _ = self.read()
        return {str(k): str(v) for k, v in metadata.get("defaults", {}).items()}

    def set_migration_version(self, version: int) -> None:
        with self._lock:
            metadata, secrets = self.read()
            metadata["migration_version"] = int(version)
            self.save(metadata, secrets)
