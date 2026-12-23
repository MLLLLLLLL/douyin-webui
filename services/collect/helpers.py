from typing import Any


def build_save_choice(save_media: bool, save_excel: bool) -> str:
    """把两个保存开关收敛为导出层使用的保存组合。"""
    if save_media and save_excel:
        return 'all'
    if save_media:
        return 'media'
    if save_excel:
        return 'excel'
    return 'none'


def safe_str(value: Any, default: str = '') -> str:
    if value is None or value == '' or str(value).lower() in ('nan', 'none', 'null'):
        return default
    return str(value).strip().replace('\n', ' ').replace('\r', ' ')


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (ValueError, TypeError):
        return default
