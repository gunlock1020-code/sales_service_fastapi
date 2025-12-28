# core/config_loader.py
"""
Smart Factory / Sales Service - Config Loader

核心目的
- 統一讀取 config.ini 的位置規則（避免每支程式各自讀、各自爆）
- 統一把 config.ini 內的「相對路徑」轉成「以 config.ini 所在資料夾為基準」的絕對路徑

主要函式
- load_config(): 讀取設定檔，回傳 (cfg, config_path, base_dir)
- resolve_path(): 將字串路徑（可相對/可絕對）解析成 Path
- get_str(): 取設定值（可 required）
- get_path(): 取路徑設定值並 resolve（可 required）
"""

from __future__ import annotations

import os
import configparser
from pathlib import Path
from typing import Optional, Tuple


ENV_CONFIG_INI_PATH = "CONFIG_INI_PATH"


def _project_root() -> Path:
    """
    預期本檔位置：<project_root>/core/config_loader.py
    所以 project_root = parents[1]
    """
    return Path(__file__).resolve().parents[1]


def find_config_path(explicit: Optional[Path | str] = None) -> Path:
    """
    取得 config.ini 的路徑優先順序：
    1) explicit 參數
    2) 環境變數 CONFIG_INI_PATH
    3) <project_root>/config.ini
    """
    if explicit:
        p = Path(explicit)
        return p if p.is_absolute() else (_project_root() / p).resolve()

    env = os.getenv(ENV_CONFIG_INI_PATH)
    if env:
        return Path(env).expanduser().resolve()

    return (_project_root() / "config.ini").resolve()


def load_config(explicit: Optional[Path | str] = None) -> Tuple[configparser.ConfigParser, Path, Path]:
    """
    讀取 config.ini，回傳 (cfg, config_path, base_dir)
    - cfg: ConfigParser 物件
    - config_path: 實際讀取到的 config.ini 路徑
    - base_dir: config.ini 所在的資料夾（用來解析相對路徑）
    """
    config_path = find_config_path(explicit)
    if not config_path.exists():
        raise RuntimeError(f"config.ini not found: {config_path}")

    cfg = configparser.ConfigParser()
    cfg.read(config_path)

    base_dir = config_path.parent
    return cfg, config_path, base_dir


def resolve_path(value: Optional[str], base_dir: Path) -> Optional[Path]:
    """
    將 value 解析成絕對 Path：
    - None/空字串 -> None
    - 絕對路徑 -> 그대로
    - 相對路徑 -> base_dir / value
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None

    p = Path(s).expanduser()
    if p.is_absolute():
        return p

    return (base_dir / p).resolve()


def get_str(
    cfg: configparser.ConfigParser,
    section: str,
    key: str,
    *,
    required: bool = False,
    fallback: Optional[str] = None,
) -> Optional[str]:
    """
    取得字串設定值：
    - required=True 時若不存在/空值 -> raise
    """
    v = cfg.get(section, key, fallback=fallback)
    if v is None:
        if required:
            raise RuntimeError(f"Missing [{section}] {key} in config.ini")
        return None

    v = str(v).strip()
    if required and not v:
        raise RuntimeError(f"Missing [{section}] {key} in config.ini")

    return v or None


def get_path(
    cfg: configparser.ConfigParser,
    section: str,
    key: str,
    *,
    base_dir: Path,
    required: bool = False,
) -> Optional[Path]:
    """
    取得路徑設定值並解析成 Path
    """
    v = get_str(cfg, section, key, required=required)
    p = resolve_path(v, base_dir)
    if required and p is None:
        raise RuntimeError(f"Missing [{section}] {key} in config.ini")
    return p
