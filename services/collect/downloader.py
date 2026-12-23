
import os

import ast

import hashlib

import asyncio

import httpx


import uuid

from contextlib import asynccontextmanager

from datetime import datetime, timezone, timedelta

from typing import Optional, List, Dict, Union

from urllib.parse import urlparse, urljoin

from pathlib import Path

from tqdm import tqdm

from services.collect.logger import logger

from douyin_get.core.media_limits import max_bytes_for_kind

from utils.app_paths import get_runtime_root
from utils.filename_safety import safe_component
from utils.progress import emit_progress
from utils.media_catalog import register_media_file
from services.collect.security import path_under, validate_sec_uid

from utils.video_quality import choose_video_variant

from utils.download_security import validate_download_url
from services.collect.errors import TaskCancelledError

try:

    from PIL import Image

    from pillow_heif import register_heif_opener

    register_heif_opener()

    HEIF_SUPPORT = True

except ImportError:

    HEIF_SUPPORT = False

BEIJING_TZ = timezone(timedelta(hours=8))

_MAX_REDIRECTS = 6

class _UnrecoverableDownloadError(RuntimeError):
    """确定性不可恢复的下载错误（大小超限、URL 校验失败、HTTP 4xx 等）。

    此类错误重试也无法成功，直接抛出，避免整轮无意义的全量重试。
    """

def _md5_hexdigest(path: str) -> str:

    digest = hashlib.md5()

    with open(path, 'rb') as f:

        for chunk in iter(lambda: f.read(1024 * 1024), b''):

            digest.update(chunk)

    return digest.hexdigest()

def timestamp_to_year_month(timestamp: Union[int, float, str, None]) -> str:

    if timestamp is None:

        return 'unknown'

    try:

        ts = int(timestamp)

        if ts <= 0:

            return 'unknown'

        dt = datetime.fromtimestamp(ts, BEIJING_TZ)

        return dt.strftime('%Y-%m')

    except (ValueError, OSError, TypeError):

        return 'unknown'

class MediaDownloader:

    ALLOWED_EXTENSIONS = {

        '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.heic', '.heif', '.avif',

        '.mp4', '.avi', '.mov', '.wmv', '.flv', '.webm', '.mkv',

        '.mp3', '.wav', '.ogg', '.aac', '.flac'

    }

    def __init__(self, upload_dir: str = None, sec_uid: str = None, max_workers: int = 3):

        runtime_root = get_runtime_root()

        upload_dir = upload_dir or str((runtime_root / 'datas' / 'media_datas' / 'collect').resolve())

        if sec_uid:

            upload_dir = str(path_under(Path(upload_dir), validate_sec_uid(sec_uid)))

        self.upload_dir = upload_dir

        self.sec_uid = sec_uid

        self.max_workers = max_workers

        self._semaphore = asyncio.Semaphore(max_workers)

        self._client: Optional[httpx.AsyncClient] = None

        os.makedirs(self.upload_dir, exist_ok=True)

        self._initialized = True

    async def _get_client(self) -> httpx.AsyncClient:

        if self._client is None or self._client.is_closed:

            self._client = httpx.AsyncClient(

                headers={

                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',

                    'Accept': '*/*',

                    'Connection': 'keep-alive'

                },

                follow_redirects=False,

                timeout=httpx.Timeout(60.0, connect=30.0)

            )

        return self._client

    def _validate_download_url(self, url: str) -> str:

        """使用共享的 URL、端口和 DNS 地址策略。"""

        return validate_download_url(url)

    @asynccontextmanager

    async def _stream_safe(self, client: httpx.AsyncClient, url: str, timeout: float):

        """手动跟随重定向（最多 _MAX_REDIRECTS 跳），逐跳校验目标 URL。"""

        current_url = self._validate_download_url(url)

        for _ in range(_MAX_REDIRECTS + 1):

            async with client.stream("GET", current_url, timeout=timeout, follow_redirects=False) as response:

                if response.status_code in (301, 302, 303, 307, 308):

                    location = response.headers.get("location")

                    if not location:

                        raise RuntimeError(f"重定向缺少 Location 头: {current_url[:80]}")

                    current_url = urljoin(current_url, location)

                    self._validate_download_url(current_url)

                    continue

                yield response

                return

        raise RuntimeError(f"重定向次数超过上限: {url[:80]}")

    async def close(self):

        if self._client and not self._client.is_closed:

            await self._client.aclose()

            self._client = None

    async def __aenter__(self):

        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):

        await self.close()

        return False

    def _detect_extension(self, file_path: str) -> str:

        try:

            with open(file_path, 'rb') as f:

                header = f.read(20)

            if header.startswith(b'\xff\xd8'):

                return '.jpg'

            elif header.startswith(b'\x89PNG'):

                return '.png'

            elif header.startswith(b'GIF8'):

                return '.gif'

            elif header.startswith(b'RIFF') and header[8:12] == b'WEBP':

                return '.webp'

            elif header.startswith(b'\x00\x00\x00') and b'ftyp' in header[:12]:

                ftyp_pos = header.find(b'ftyp')

                brand = header[ftyp_pos + 4:ftyp_pos + 8]

                if brand in (b'heic', b'mif1', b'heix'):

                    return '.heic'

                elif brand in (b'avif', b'avis'):

                    return '.avif'

                else:

                    return '.mp4'

            elif header.startswith(b'ID3') or header.startswith(b'\x49\x44\x33'):

                return '.mp3'

            return '.jpg'

        except (IOError, OSError):

            return '.jpg'

    def _convert_heic_to_jpeg(self, file_path: str) -> str:

        if not HEIF_SUPPORT:

            logger.warning("pillow-heif 未安装，无法转换 HEIC 格式")

            return file_path

        try:

            img = Image.open(file_path)

            jpeg_path = file_path.rsplit('.', 1)[0] + '.jpg'

            if img.mode in ('RGBA', 'P'):

                img = img.convert('RGB')

            img.save(jpeg_path, 'JPEG', quality=95)

            os.remove(file_path)

            logger.debug(f"HEIC 转换成功: {file_path} -> {jpeg_path}")

            return jpeg_path

        except Exception as e:

            logger.warning(f"HEIC 转换失败: {e}")

            return file_path

    def _get_extension_from_url(self, url: str) -> str:

        parsed = urlparse(url)

        path = parsed.path.lower()

        for ext in self.ALLOWED_EXTENSIONS:

            if path.endswith(ext):

                return ext

        return ''

    def _generate_filename(self, content: bytes, ext: str) -> str:

        md5 = hashlib.md5(content).hexdigest()

        return f"{md5}{ext}"

    async def download(self, url: str, subdir: str = 'images', timeout: float = 30.0,

                       max_retries: int = 2, year_month: str = None, should_cancel=None,
                       name_hint: str | None = None) -> Optional[str]:

        if not url:

            return None

        save_dir = os.path.join(self.upload_dir, subdir, year_month) if year_month else os.path.join(self.upload_dir, subdir)

        os.makedirs(save_dir, exist_ok=True)

        async with self._semaphore:

            for attempt in range(max_retries + 1):

                if should_cancel and should_cancel():

                    raise TaskCancelledError("任务已被用户停止")

                temp_path = None

                try:

                    client = await self._get_client()

                    temp_path = os.path.join(save_dir, f"temp_{uuid.uuid4().hex}_{attempt}.tmp")

                    async with self._stream_safe(client, url, timeout) as response:

                        if response.status_code != 200:

                            if 400 <= response.status_code < 500:

                                # 4xx 为确定性错误（资源不存在/被拒等），重试无法成功，直接抛出
                                raise _UnrecoverableDownloadError(f"HTTP客户端错误 [{response.status_code}]: {url[:80]}")

                            raise RuntimeError(f"HTTP服务器错误 [{response.status_code}]: {url[:80]}")

                        max_bytes = max_bytes_for_kind("video" if subdir == "videos" else "image")

                        content_length = int(response.headers.get("content-length") or 0)

                        if content_length > max_bytes:

                            # 大小超限为确定性错误，重试结果不变，直接抛出
                            raise _UnrecoverableDownloadError(f"媒体文件过大: {content_length} > {max_bytes}")

                        size = 0

                        transfer_id = temp_path

                        emit_progress(

                            "file",

                            stage="start",

                            file_name=os.path.basename(urlparse(url).path) or "media",

                            file_kind="video" if subdir == "videos" else "image",

                            transfer_id=transfer_id,

                        )

                        with open(temp_path, 'wb') as f:

                            async for chunk in response.aiter_bytes(chunk_size=65536):

                                if should_cancel and should_cancel():

                                    raise TaskCancelledError("任务已被用户停止")

                                if chunk:

                                    size += len(chunk)

                                    if size > max_bytes:

                                        # 超出限制为确定性错误，重试无法成功，直接抛出
                                        raise _UnrecoverableDownloadError(f"媒体文件超过大小限制: {max_bytes}")

                                    await asyncio.to_thread(f.write, chunk)

                                    emit_progress(

                                        "file",

                                        stage="downloading",

                                        file_name=os.path.basename(urlparse(url).path) or "media",

                                        file_kind="video" if subdir == "videos" else "image",

                                        transfer_id=transfer_id,

                                        bytes_written=size,

                                        bytes_total=content_length,

                                    )

                    # 落盘前完整性校验：Content-Length 已知时要求实际字节数一致，
                    # 避免连接中断产生的截断文件被永久保存（可重试的瞬时错误走现有重试逻辑）
                    if content_length > 0:

                        if size != content_length:

                            raise RuntimeError(f"下载不完整: 实际 {size} 字节, 期望 {content_length} 字节: {url[:80]}")

                    elif size <= 0:

                        # Content-Length 缺失/为 0 时，至少要求下载内容非空
                        raise RuntimeError(f"下载内容为空(0 字节): {url[:80]}")

                    content_hash = await asyncio.to_thread(_md5_hexdigest, temp_path)

                    ext = self._get_extension_from_url(url) or self._detect_extension(temp_path)

                    if ext == '.heic':

                        converted_path = self._convert_heic_to_jpeg(temp_path)

                        if converted_path != temp_path:

                            ext = '.jpg'

                            content_hash = await asyncio.to_thread(_md5_hexdigest, converted_path)

                            temp_path = converted_path

                    filename = f"{content_hash}{ext}"

                    if name_hint:
                        stem = safe_component(name_hint, fallback="", max_length=80)
                        if stem:
                            candidate = f"{stem}{ext}"
                            candidate_path = os.path.join(save_dir, candidate)
                            if os.path.exists(candidate_path):
                                existing_hash = await asyncio.to_thread(_md5_hexdigest, candidate_path)
                                if existing_hash != content_hash:
                                    candidate = f"{stem}_{content_hash[:8]}{ext}"
                            filename = candidate

                    final_path = os.path.join(save_dir, filename)

                    if os.path.exists(final_path):

                        os.remove(temp_path)

                    elif temp_path != final_path:

                        os.replace(temp_path, final_path)

                    await asyncio.to_thread(register_media_file, final_path)

                    emit_progress(

                        "file",

                        stage="done",

                        file_name=filename,

                        file_kind="video" if subdir == "videos" else "image",

                        transfer_id=transfer_id,

                        bytes_written=size,

                        bytes_total=content_length,

                    )

                    return filename

                except (asyncio.CancelledError, TaskCancelledError):

                    raise

                except ValueError as e:

                    # URL 校验失败（内网/协议/端口等确定性错误）：重试无意义，直接抛出
                    raise _UnrecoverableDownloadError(f"下载地址校验失败: {e}") from e

                except _UnrecoverableDownloadError as e:

                    logger.error(f"下载失败(不可恢复): {url[:50]}... - {e}")

                    raise

                except Exception as e:

                    if attempt == max_retries:

                        logger.error(f"下载失败: {url[:50]}... - {e}")

                    else:

                        # 仅非最后一轮失败时退避等待，避免重试循环结束时无谓 sleep
                        await asyncio.sleep(0.5 * (attempt + 1))

                finally:

                    if temp_path and os.path.exists(temp_path):

                        try:

                            os.remove(temp_path)

                        except OSError:

                            pass

        return None

    async def download_first_valid(self, urls: List[str], subdir: str = 'images',
                                   year_month: str = None, should_cancel=None,
                                   name_hint: str | None = None) -> Optional[str]:
        for url in urls:
            if not url:
                continue
            try:
                result = await self.download(url, subdir, year_month=year_month, should_cancel=should_cancel, name_hint=name_hint)
            except _UnrecoverableDownloadError as exc:
                # 单个镜像地址 4xx / 超限 / 校验失败是该地址的确定性错误，
                # 记录后继续尝试下一个备用地址，不让异常逃到条目/批次层面
                logger.warning(f"备用地址下载失败(不可恢复)，尝试下一个: {url[:50]}... - {exc}")
                continue
            if result:
                return result
        if urls:
            logger.warning(f"所有备用URL下载失败: {urls[0][:50]}...")
        return None

    def _is_url(self, value: str) -> bool:

        return bool(value and (value.startswith('http://') or value.startswith('https://')))

    def _is_url_list(self, value: str) -> bool:

        if not value:

            return False

        try:

            parsed = ast.literal_eval(value)

            if isinstance(parsed, list) and len(parsed) > 0:

                first = parsed[0]

                if isinstance(first, str):

                    return self._is_url(first)

                elif isinstance(first, list) and len(first) > 0:

                    return self._is_url(first[0])

        except (ValueError, SyntaxError):

            pass

        return False

    def _is_video_variant_list(self, value: str) -> bool:

        if not value:

            return False

        try:

            parsed = ast.literal_eval(value)

        except (ValueError, SyntaxError):

            return False

        return (

            isinstance(parsed, list)

            and bool(parsed)

            and all(isinstance(item, dict) for item in parsed)

            and any(item.get("url") or item.get("play_addr") for item in parsed)

        )

    def _parse_url_list(self, value: str) -> Optional[List]:

        try:

            return ast.literal_eval(value)

        except (ValueError, SyntaxError):

            return None

    def _flatten_saved_media_names(self, value) -> List[str]:

        if value is None:

            return []

        if isinstance(value, str):

            cleaned = value.strip()

            if not cleaned or self._is_url(cleaned):

                return []

            try:

                parsed = ast.literal_eval(cleaned)

            except (ValueError, SyntaxError):

                return [cleaned]

            if parsed == cleaned:

                return [cleaned]

            return self._flatten_saved_media_names(parsed)

        if isinstance(value, (list, tuple, set)):

            names = []

            for item in value:

                names.extend(self._flatten_saved_media_names(item))

            return names

        return []

    def _is_safe_saved_media_name(self, name: str) -> bool:

        if not name or self._is_url(name):

            return False

        path = Path(name)

        return not path.is_absolute() and ".." not in path.parts

    def _saved_media_file_exists(self, folder: str, filename: str, year_month: str = None) -> bool:

        if not self._is_safe_saved_media_name(filename):

            return False

        base_dir = Path(self.upload_dir) / folder

        candidate_dirs = [base_dir / year_month] if year_month else []

        candidate_dirs.append(base_dir)

        for directory in candidate_dirs:

            path = directory / filename

            if path.is_file() and path.stat().st_size > 0:

                return True

        return False

    def _saved_media_complete(self, value, folder: str, year_month: str = None) -> bool:

        if self.has_url({"value": str(value or "")}, ["value"]):

            return False

        names = self._flatten_saved_media_names(value)

        if not names:

            return False

        return all(self._saved_media_file_exists(folder, name, year_month) for name in names)

    async def download_field(

        self,

        value: str,

        folder: str,

        year_month: str = None,

        video_quality: str = "auto",

        should_cancel=None,
        name_hint: str | None = None,

    ) -> Optional[str]:

        if not value:

            return None

        if self._is_url(value):

            result = await self.download(value, folder, year_month=year_month, should_cancel=should_cancel, name_hint=name_hint)

            return result if result else None

        if folder == "videos" and self._is_video_variant_list(value):

            variants = self._parse_url_list(value)

            if not variants:

                return None

            selected = choose_video_variant(variants, video_quality)

            if not selected:

                return None

            logger.info(

                f"选择视频清晰度 {video_quality}: "

                f"{selected.get('height') or '未知'}p "

                f"{selected.get('bit_rate') or 0}bps"

            )

            result = await self.download(selected["url"], folder, year_month=year_month, should_cancel=should_cancel, name_hint=name_hint)

            return str([result]) if result else None

        if self._is_url_list(value):

            urls = self._parse_url_list(value)

            if not urls:

                return None

            if isinstance(urls[0], list):

                results = []

                for index, url_list in enumerate(urls, 1):

                    if url_list:

                        hint = f"{name_hint}_{index}" if name_hint else None

                        r = await self.download_first_valid(url_list, folder, year_month, should_cancel=should_cancel, name_hint=hint)

                        results.append(r if r else url_list)

                return str(results) if results else None

            else:

                result = await self.download_first_valid(urls, folder, year_month, should_cancel=should_cancel, name_hint=name_hint)

                return str([result]) if result else None

        return None

    async def download_items_media(self, items: List[Dict], id_field: str, 

                                   media_fields: Dict[str, str], 

                                   media_config: Dict = None,

                                   update_callback = None,

                                   batch_size: int = 100,

                                   time_field: str = 'create_time',

                                   video_timestamp: Union[int, float, None] = None,

                                   video_quality: str = "auto", should_cancel=None) -> Dict:

        if media_config is None:

            media_config = {k: True for k in media_fields.keys()}

        stats = {field: 0 for field in media_fields.keys()}
        stats['skipped'] = 0
        stats['failed'] = 0
        url_updates = {}
        failed: List[Dict] = []

        skip_existing = bool((media_config or {}).get('_skip_downloaded_media'))
        year_month = timestamp_to_year_month(video_timestamp) if video_timestamp else None

        async def download_one(item_id, field, folder, value, item_year_month):
            if should_cancel and should_cancel():
                raise TaskCancelledError("任务已被用户停止")
            try:
                result = await self.download_field(
                    value,
                    folder,
                    item_year_month,
                    video_quality=video_quality,
                    should_cancel=should_cancel,
                    name_hint=f"{item_id}_{field}",
                )
            except (asyncio.CancelledError, TaskCancelledError):
                raise
            except Exception as exc:
                return item_id, field, None, exc
            return item_id, field, result, None

        tasks = []
        cancelled_during_build = False
        for item in items:
            if should_cancel and should_cancel():
                cancelled_during_build = True
                break
            item_id = item.get(id_field)
            if not item_id:
                continue
            item_year_month = year_month or timestamp_to_year_month(item.get(time_field))
            for field, folder in media_fields.items():
                if not media_config.get(field, media_config.get(folder, True)):
                    continue
                value = item.get(field)
                if not value:
                    continue
                if skip_existing and self._saved_media_complete(value, folder, item_year_month):
                    stats['skipped'] += 1
                    continue
                tasks.append(asyncio.create_task(
                    download_one(item_id, field, folder, value, item_year_month)
                ))

        if cancelled_during_build:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise TaskCancelledError("任务已被用户停止")

        if not tasks:
            return {'stats': stats, 'updates': url_updates, 'failed': failed}

        try:
            for future in tqdm(asyncio.as_completed(tasks), total=len(tasks), desc="下载媒体", unit="个"):
                item_id, field, result, error = await future
                if error is not None:
                    # 单个条目/字段的确定性失败（4xx、超限、URL 校验）不中止整批：
                    # 记入失败列表后继续其余任务（P1：一次 403 中止整批媒体下载）
                    stats['failed'] += 1
                    failed.append({'id': item_id, 'field': field, 'error': str(error)})
                    logger.warning(f"媒体下载失败，跳过 [{item_id}] {field}: {error}")
                    continue
                if result:
                    stats[field] += 1
                    url_updates.setdefault(item_id, {})[field] = result
                    if update_callback and len(url_updates) >= batch_size:
                        update_callback(url_updates)
                        url_updates = {}
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        return {'stats': stats, 'updates': url_updates, 'failed': failed}

    async def download_avatars_stickers(self, items: List[Dict], id_field: str,

                                        media_config: Dict = None,

                                        update_callback = None,

                                        batch_size: int = 100,

                                        time_field: str = 'create_time',

                                        video_timestamp: Union[int, float, None] = None, should_cancel=None) -> Dict:

        if media_config is None:

            media_config = {'avatars': True, 'stickers': True}

        stats = {'avatars': 0, 'stickers': 0}
        stats['skipped'] = 0
        stats['failed'] = 0

        url_updates = {}

        skip_existing = bool((media_config or {}).get('_skip_downloaded_media'))

        year_month = timestamp_to_year_month(video_timestamp) if video_timestamp else None

        tasks = []

        for item in items:

            if should_cancel and should_cancel():

                raise TaskCancelledError("任务已被用户停止")

            item_id = item.get(id_field)

            if not item_id:

                continue

            item_year_month = year_month or timestamp_to_year_month(item.get(time_field))

            if media_config.get('avatars', True):

                avatar = item.get('user_avatar')

                if skip_existing and self._saved_media_complete(avatar, 'avatars', item_year_month):

                    stats['skipped'] += 1

                    avatar = None

                if avatar and self._is_url(avatar):

                    tasks.append(('avatars', item_id, avatar, item_year_month))

            if media_config.get('stickers', True):

                sticker = item.get('sticker')

                if skip_existing and self._saved_media_complete(sticker, 'stickers', item_year_month):

                    stats['skipped'] += 1

                    sticker = None

                if sticker and self._is_url(sticker):

                    tasks.append(('stickers', item_id, sticker, item_year_month))

        if not tasks:

            return {'stats': stats, 'updates': url_updates}

        results = {}

        async def download_one(task_type: str, item_id: str, url: str, year_month: str):
            try:
                result = await self.download(url, task_type, year_month=year_month, should_cancel=should_cancel, name_hint=f"{item_id}_{task_type}")
            except (asyncio.CancelledError, TaskCancelledError):
                raise
            except Exception as exc:
                # as_completed 循环中任一协程抛错会中止整轮头像/表情下载：
                # 单个失败记数后按"未下载"返回，其余任务继续
                stats['failed'] += 1
                logger.warning(f"头像/表情下载失败，跳过 [{item_id}] {task_type}: {exc}")
                return (task_type, item_id, None)
            return (task_type, item_id, result)

        download_tasks = [download_one(t[0], t[1], t[2], t[3]) for t in tasks]

        for coro in tqdm(asyncio.as_completed(download_tasks), total=len(download_tasks), desc="下载头像/表情", unit="个"):

            task_type, item_id, result = await coro

            if result:

                stats[task_type] += 1

                field = 'user_avatar' if task_type == 'avatars' else 'sticker'

                if item_id not in results:

                    results[item_id] = {}

                results[item_id][field] = result

                if update_callback and len(results) >= batch_size:

                    update_callback(results)

                    results.clear()

        url_updates = results

        return {'stats': stats, 'updates': url_updates}

    def has_url(self, item: Dict, fields: List[str]) -> bool:

        for field in fields:

            value = item.get(field)

            if value and ('http://' in value or 'https://' in value):

                return True

        return False
