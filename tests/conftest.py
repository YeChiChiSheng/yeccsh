"""测试夹具：把配置、存储根、Qt 平台全部隔离到临时目录。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import pytest  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yeccsh.paths as paths  # noqa: E402
from yeccsh.config import Config  # noqa: E402


@pytest.fixture
def data_home(tmp_path, monkeypatch):
    """把 %APPDATA% 与日志/图片存储根都指到临时目录，绝不碰真实数据。"""
    appdata = tmp_path / "appdata"
    appdata.mkdir()
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setenv("APPDATA", str(appdata))
    paths.set_storage_root(storage)
    yield appdata
    # 复原，避免影响后续用例
    paths.set_storage_root(storage)


@pytest.fixture
def config(data_home) -> Config:
    cfg = Config()
    cfg.set("projects", [
        {"id": "default", "name": "默认项目", "color": "#4E9CFF"},
        {"id": "work", "name": "工作", "color": "#FFFFFF", "keywords": ["客户", "甲方"]},
    ])
    cfg.update_section("storage", root=str(paths.storage_root()))
    cfg.save()
    return cfg


@pytest.fixture
def services(config):
    from yeccsh.services.backup import BackupService
    from yeccsh.services.knowledge import KnowledgeService
    from yeccsh.services.messages import MessageStore
    from yeccsh.services.telegram import TelegramService
    from yeccsh.services.wechat import WeChatService

    return {
        "backup": BackupService(config),
        "knowledge": KnowledgeService(config),
        "messages": MessageStore(),
        "wechat": WeChatService(config),
        "telegram": TelegramService(config),
    }


@pytest.fixture
def scheduler(config):
    from yeccsh.services.scheduler import TaskScheduler

    return TaskScheduler(config)
