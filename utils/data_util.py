
import json

import os

import re

import time

import openpyxl

import requests

from loguru import logger

from retry import retry

from douyin_get.core.media_limits import max_bytes_for_kind

from douyin_get.core.http_security import requests_verify

from douyin_get.douyin.request_prep import WEB_FINGERPRINT

from utils.progress import emit_progress
from utils.douyin_fields import gender_text
from utils.media_catalog import register_media_file
from utils.download_security import validate_download_url

from utils.video_quality import (

    choose_video_variant,

    extract_video_variants,

)

MEDIA_REQUEST_HEADERS = {

    "user-agent": WEB_FINGERPRINT["user_agent"],

    "referer": "https://www.douyin.com/",

}

VIDEO_AWEME_TYPES = {

    0,

    4,

    51,

    55,

    58,

    61,

    109,

}

def norm_str(str):

    from utils.filename_safety import safe_component

    return safe_component(str, fallback="", max_length=0)

def norm_text(text):

    ILLEGAL_CHARACTERS_RE = re.compile(r'[\000-\010]|[\013-\014]|[\016-\037]')

    text = ILLEGAL_CHARACTERS_RE.sub(r'', text)

    return text

def timestamp_to_str(timestamp):

    timestamp_value = float(timestamp or 0)

    if timestamp_value > 10_000_000_000:

        timestamp_value = timestamp_value / 1000

    time_local = time.localtime(timestamp_value)

    dt = time.strftime("%Y-%m-%d %H:%M:%S", time_local)

    return dt

def extract_image_urls(images):

    if not isinstance(images, list):

        return []

    urls = []

    for item in images:

        if isinstance(item, str):

            urls.append(item)

            continue

        if isinstance(item, dict):

            if 'url_list' in item and isinstance(item['url_list'], list):

                for url in item['url_list']:

                    if isinstance(url, str) and url not in urls:

                        urls.append(url)

                continue

            image_url = item.get('url')

            if isinstance(image_url, str):

                urls.append(image_url)

                continue

            origin_url = item.get('origin_url', {})

            if isinstance(origin_url, dict):

                url_list = origin_url.get('url_list', [])

                if isinstance(url_list, list):

                    for url in url_list:

                        if isinstance(url, str) and url not in urls:

                            urls.append(url)

                continue

    return urls

def _first_media_url(container) -> str:
    """从 url_list / 单个 URL 中取第一个非空字符串，忽略 None 等非字符串项。"""
    if isinstance(container, str):
        return container if container.strip() else ""
    if isinstance(container, dict):
        urls = container.get('url_list') or []
    elif isinstance(container, list):
        urls = container
    else:
        return ""
    if isinstance(urls, list):
        for url in urls:
            if isinstance(url, str) and url.strip():
                return url
    return ""


def handle_work_info(data):

    sec_uid = data['author']['sec_uid']

    user_url = f'https://www.douyin.com/user/{sec_uid}'

    user_desc = data['author']['signature'] if 'signature' in data['author'] else '未知'

    following_count = data['author']['following_count'] if 'following_count' in data['author'] else '未知'

    follower_count = data['author']['follower_count'] if 'follower_count' in data['author'] else '未知'

    total_favorited = data['author']['total_favorited'] if 'total_favorited' in data['author'] else '未知'

    aweme_count = data['author']['aweme_count'] if 'aweme_count' in data['author'] else '未知'

    user_id = data['author']['unique_id'] if 'unique_id' in data['author'] else '未知'

    user_age = data['author']['user_age'] if 'user_age' in data['author'] else '未知'

    gender = gender_text(data['author'].get('gender'))

    try:

        ip_location = data['user']['ip_location']

    except KeyError:

        ip_location = '未知'

    aweme_id = data['aweme_id']

    nickname = data['author']['nickname']

    author_avatar = _first_media_url(data.get('author', {}).get('avatar_thumb'))

    video_cover = _first_media_url((data.get('video') or {}).get('cover'))

    title = data['desc']

    desc = data['desc']

    admire_count = data['statistics']['admire_count'] if 'admire_count' in data['statistics'] else 0

    digg_count = data['statistics']['digg_count']

    comment_count = data['statistics']['comment_count']

    collect_count = data['statistics']['collect_count']

    share_count = data['statistics']['share_count']

    video = data.get('video') or {}

    video_variants = extract_video_variants(video)

    selected_variant = choose_video_variant(video_variants, "auto")

    video_addr = (selected_variant["url"] if selected_variant else "") or _first_media_url(
        (data.get('video') or {}).get('play_addr')
    )

    images = extract_image_urls(data['images'] if 'images' in data else [])

    create_time = data['create_time']

    text_extra = data['text_extra'] if 'text_extra' in data else []

    text_extra = text_extra if text_extra else []

    topics = []

    for item in text_extra:

        hashtag_name = item['hashtag_name'] if 'hashtag_name' in item else ''

        if hashtag_name:

            topics.append(hashtag_name)

    work_type = '未知'

    aweme_type = data.get('aweme_type')

    if aweme_type == 68:

        work_type = '图集'

    elif aweme_type in VIDEO_AWEME_TYPES or video_addr:

        work_type = '视频'

    return {

        'work_id': aweme_id,

        'work_url': f'https://www.douyin.com/video/{aweme_id}',

        'aweme_type': aweme_type,

        'work_type': work_type,

        'title': title,

        'desc': desc,

        'admire_count': admire_count,

        'digg_count': digg_count,

        'comment_count': comment_count,

        'collect_count': collect_count,

        'share_count': share_count,

        'video_addr': video_addr,

        'video_variants': video_variants,

        'images': images,

        'topics': topics,

        'create_time': create_time,

        'video_cover': video_cover,

        'user_url': user_url,

        'user_id': user_id,

        'nickname': nickname,
        'author': {'nickname': nickname, 'sec_uid': sec_uid},

        'author_avatar': author_avatar,

        'user_desc': user_desc,

        'following_count': following_count,

        'follower_count': follower_count,

        'total_favorited': total_favorited,

        'aweme_count': aweme_count,

        'user_age': user_age,

        'gender': gender,

        'ip_location': ip_location

    }

def _xlsx_cell_safe(value: str) -> str:
    """XLSX 公式注入防护：以 = + - @ 开头的字符串加 ' 前缀强制按文本存储。

    与 CSV 导出侧 _csv_export_safe 的防护对齐，防止恶意标题/描述被 Excel
    当作公式执行（CSV 注入 / Formula Injection）。
    """
    if value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value

def save_to_xlsx(datas, file_path):

    wb = openpyxl.Workbook()

    ws = wb.active

    headers = ['作品id', '作品url', '作品类型', '作品标题', '描述', 'admire数量', '点赞数量', '评论数量', '收藏数量', '分享数量', '视频地址url', '图片地址url列表', '标签', '上传时间', '视频封面url', '用户主页url', '用户id', '昵称', '头像url', '用户描述', '关注数量', '粉丝数量', '作品被赞和收藏数量', '作品数量', '用户年龄', '性别', 'ip归属地']

    fields = ['work_id', 'work_url', 'work_type', 'title', 'desc', 'admire_count', 'digg_count', 'comment_count', 'collect_count', 'share_count', 'video_addr', 'images', 'topics', 'create_time', 'video_cover', 'user_url', 'user_id', 'nickname', 'author_avatar', 'user_desc', 'following_count', 'follower_count', 'total_favorited', 'aweme_count', 'user_age', 'gender', 'ip_location']

    ws.append(headers)

    for data in datas:

        ws.append([_xlsx_cell_safe(norm_text(str(data.get(field, "")))) for field in fields])

    wb.save(file_path)

    logger.info(f'数据保存至 {file_path}')

_MAX_MEDIA_REDIRECTS = 5


def _safe_media_get(url, headers, timeout):
    """媒体下载 GET：逐跳校验 URL，手动跟随重定向，避免 SSRF 与越界跳转。"""
    from urllib.parse import urljoin

    try:
        current = validate_download_url(url)
    except ValueError as exc:
        raise RuntimeError(f"媒体地址不安全: {exc}") from exc

    for _ in range(_MAX_MEDIA_REDIRECTS + 1):
        response = requests.get(
            current,
            headers=headers,
            stream=True,
            timeout=timeout,
            verify=requests_verify(),
            allow_redirects=False,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise RuntimeError("媒体下载重定向缺少 Location")
            current = urljoin(current, location)
            try:
                validate_download_url(current)
            except ValueError as exc:
                raise RuntimeError(f"媒体重定向到不安全地址: {exc}") from exc
            continue
        return response
    raise RuntimeError("媒体下载重定向次数超过上限")


def download_media(path, name, url, type):

    max_bytes = max_bytes_for_kind(type)

    if type == 'image':

        res = _safe_media_get(url, MEDIA_REQUEST_HEADERS, 30)

        res.raise_for_status()

        content_length = int(res.headers.get("content-length") or 0)

        if content_length > max_bytes:

            raise RuntimeError(f"图片下载失败，文件过大: {content_length} > {max_bytes}")

        output_path = path + '/' + name + '.jpg'

        emit_progress(

            "file",

            stage="start",

            file_name=f"{name}.jpg",

            file_kind=type,

            transfer_id=output_path,

        )

        size = 0

        try:

            with open(output_path, mode="wb") as f:

                for data in res.iter_content(chunk_size=256 * 1024):

                    if not data:

                        continue

                    if size + len(data) > max_bytes:

                        raise RuntimeError(f"图片下载失败，文件超过大小限制: {max_bytes}")

                    f.write(data)

                    size += len(data)

                    emit_progress(

                        "file",

                        stage="downloading",

                        file_name=f"{name}.jpg",

                        file_kind=type,

                        transfer_id=output_path,

                        bytes_written=size,

                        bytes_total=content_length,

                    )

        except (RuntimeError, requests.RequestException):

            if os.path.exists(output_path):

                os.remove(output_path)

            raise

        emit_progress(

            "file",

            stage="done",

            file_name=f"{name}.jpg",

            file_kind=type,

            transfer_id=output_path,

            bytes_written=size,

        )

    elif type == 'video':

        output_path = path + '/' + name + '.mp4'
        # Resume only private partial files. A final .mp4 becomes visible after
        # the response has completed and passed its byte-count check.
        partial_path = output_path + '.part'

        emit_progress(

            "file",

            stage="start",

            file_name=f"{name}.mp4",

            file_kind=type,

            transfer_id=output_path,

        )

        # 检查已有文件大小（断点续传）
        existing_size = 0

        if os.path.exists(partial_path):

            existing_size = os.path.getsize(partial_path)

        headers = {**MEDIA_REQUEST_HEADERS}

        if existing_size > 0:

            headers["Range"] = f"bytes={existing_size}-"

        res = _safe_media_get(url, headers, 60)
        try:
            res.raise_for_status()
            content_type = (res.headers.get("content-type") or "").lower()
            if "text/html" in content_type:
                raise RuntimeError(f"视频下载失败，返回了 HTML 而不是媒体内容: {url}")

            raw_length = res.headers.get("content-length")
            try:
                response_size = int(raw_length) if raw_length is not None else None
            except ValueError as exc:
                raise RuntimeError("视频下载失败，Content-Length 无效") from exc
            if response_size is not None and response_size < 0:
                raise RuntimeError("视频下载失败，Content-Length 无效")

            if res.status_code == 206:
                content_range = re.fullmatch(
                    r"bytes ([0-9]+)-([0-9]+)/([0-9]+)",
                    (res.headers.get("content-range") or "").strip(),
                    flags=re.IGNORECASE,
                )
                if content_range is None:
                    raise RuntimeError("视频下载失败，Content-Range 无效或缺少资源总长")
                start, end, total_size = map(int, content_range.groups())
                if start != existing_size or not start <= end < total_size:
                    raise RuntimeError("视频下载失败，Content-Range 与续传位置不一致")
                range_size = end - start + 1
                if response_size is not None and response_size != range_size:
                    raise RuntimeError("视频下载失败，Content-Length 与区间长度不一致")
                response_size = range_size
                mode = "ab"
            else:
                # 服务器忽略 Range 时丢弃旧断点，从头下载。
                existing_size = 0
                mode = "wb"
                total_size = response_size or 0

            if total_size > max_bytes:
                raise RuntimeError(f"视频下载失败，文件过大: {total_size} > {max_bytes}")

            size = existing_size
            try:
                with open(partial_path, mode=mode) as f:
                    for data in res.iter_content(chunk_size=1024 * 1024):
                        if not data:
                            continue
                        if size + len(data) > max_bytes:
                            raise RuntimeError(f"视频下载失败，文件超过大小限制: {max_bytes}")
                        if response_size is not None and size + len(data) > existing_size + response_size:
                            raise RuntimeError("视频下载失败，响应正文超过声明长度")
                        f.write(data)
                        size += len(data)
                        emit_progress(
                            "file",
                            stage="downloading",
                            file_name=f"{name}.mp4",
                            file_kind=type,
                            transfer_id=output_path,
                            bytes_written=size,
                            bytes_total=total_size,
                        )

                if size == 0:
                    raise RuntimeError(f"视频下载失败，未写入任何数据: {url}")
                if response_size is not None and size - existing_size != response_size:
                    raise RuntimeError("视频下载失败，响应正文与声明长度不一致")
            except (RuntimeError, requests.RequestException) as exc:
                if os.path.exists(partial_path):
                    if mode == "wb":
                        os.remove(partial_path)
                    elif isinstance(exc, RuntimeError):
                        # A malformed range body must not corrupt an earlier checkpoint.
                        with open(partial_path, "r+b") as f:
                            f.truncate(existing_size)
                raise

            # A valid 206 can be only one segment of the resource. Keep it private
            # for a later call until Content-Range's resource total is reached.
            if total_size > 0 and size != total_size:
                raise RuntimeError("视频下载未完成，已保留断点供下次续传")
            os.replace(partial_path, output_path)
            register_media_file(output_path)
        finally:
            res.close()

        logger.info(f'视频已保存至 {output_path}，大小 {size} 字节')

        emit_progress(

            "file",

            stage="done",

            file_name=f"{name}.mp4",

            file_kind=type,

            transfer_id=output_path,

            bytes_written=size,

            bytes_total=total_size,

        )

def save_wrok_detail(work, path):

    with open(f'{path}/detail.txt', mode="w", encoding="utf-8") as f:
        # 逐行输出到txt里

        f.write(f"作品id: {work['work_id']}\n")

        f.write(f"作品url: {work['work_url']}\n")

        f.write(f"作品类型: {work['work_type']}\n")

        f.write(f"作品标题: {work['title']}\n")

        f.write(f"描述: {work['desc']}\n")

        f.write(f"admire数量: {work['admire_count']}\n")

        f.write(f"点赞数量: {work['digg_count']}\n")

        f.write(f"评论数量: {work['comment_count']}\n")

        f.write(f"收藏数量: {work['collect_count']}\n")

        f.write(f"分享数量: {work['share_count']}\n")

        f.write(f"视频地址url: {work['video_addr']}\n")

        f.write(f"图片地址url列表: {', '.join(work['images'])}\n")

        f.write(f"标签: {', '.join(work['topics'])}\n")

        f.write(f"上传时间: {timestamp_to_str(work['create_time'])}\n")

        f.write(f"视频封面url: {work['video_cover']}\n")

        f.write(f"用户主页url: {work['user_url']}\n")

        f.write(f"用户id: {work['user_id']}\n")

        f.write(f"昵称: {work['nickname']}\n")

        f.write(f"头像url: {work['author_avatar']}\n")

        f.write(f"用户描述: {work['user_desc']}\n")

        f.write(f"关注数量: {work['following_count']}\n")

        f.write(f"粉丝数量: {work['follower_count']}\n")

        f.write(f"作品被赞和收藏数量: {work['total_favorited']}\n")

        f.write(f"作品数量: {work['aweme_count']}\n")

        f.write(f"用户年龄: {work['user_age']}\n")

        f.write(f"用户性别: {work['gender']}\n")

        f.write(f"ip归属地: {work['ip_location']}\n")

@retry(tries=3, delay=1)

def download_work(work_info, path, save_choice, video_quality: str = "auto"):

    work_id = work_info['work_id']

    from utils.filename_safety import safe_component

    user_id = safe_component(work_info.get('user_id'), fallback='unknown', max_length=80)

    title = work_info['title']

    title = norm_str(title)[:40]

    nickname = work_info['nickname']

    nickname = safe_component(nickname, fallback='unknown', max_length=20)

    if title.strip() == '':

        title = '无标题'

    safe_work_id = safe_component(work_id, fallback='unknown', max_length=64)

    save_path = f'{path}/{nickname}_{user_id}/{title}_{safe_work_id}'

    check_and_create_path(save_path)

    emit_progress(

        "item",

        stage="start",

        item_id=work_id,

        title=title,

        work_type=work_info['work_type'],

        output_path=save_path,

    )

    with open(f'{save_path}/info.json', mode='w', encoding='utf-8') as f:

        f.write(json.dumps(work_info) + '\n')

    work_type = work_info['work_type']

    save_wrok_detail(work_info, save_path)

    if work_type == '图集' and save_choice in ['media', 'media-image', 'all']:

        for img_index, img_url in enumerate(work_info['images']):

            if isinstance(img_url, str):

                try:
                    download_media(save_path, f'image_{img_index}', img_url, 'image')
                except Exception as e:
                    logger.warning(f'图片 {img_index} 下载失败: {e}')

    elif work_type == '视频' and save_choice in ['media', 'media-video', 'all']:

        selected_variant = choose_video_variant(work_info.get('video_variants') or [], video_quality)

        video_url = selected_variant["url"] if selected_variant else work_info['video_addr']

        if selected_variant:

            logger.info(

                f"选择视频清晰度 {video_quality}: "

                f"{selected_variant.get('height') or '未知'}p "

                f"{selected_variant.get('bit_rate') or 0}bps"

            )

        try:
            download_media(save_path, 'cover', work_info['video_cover'], 'image')
        except Exception as e:
            logger.warning(f'封面下载失败: {e}')

        try:
            download_media(save_path, 'video', video_url, 'video')
        except Exception as e:
            logger.warning(f'视频下载失败: {e}')

    else:

        logger.warning(

            f'作品 {work_info["work_id"]} 未识别为可下载视频或图集，'

            f'aweme_type={work_info.get("aweme_type", "unknown")}，work_type={work_type}'

        )

    logger.info(f'作品 {work_info["work_id"]} 下载完成，保存路径: {save_path}')

    emit_progress(

        "item",

        stage="done",

        item_id=work_id,

        title=title,

        work_type=work_type,

        output_path=save_path,

    )

    return save_path

def check_and_create_path(path):

    if not os.path.exists(path):

        os.makedirs(path)
