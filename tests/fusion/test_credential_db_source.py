"""凭据只认数据库：六个凭据键从 admin_config 密文行注入，`.env` 同名变量一律忽略。

钉四件事（卡18/凭据落库-卡4 的判据）：
① 库里存了密文 → ``loader.load()`` 解出明文；
② 进程环境注入同名键 → 运行期忽略，库里没有就是空串（不拿 env 顶上）；
③ 库里没有行 → 空串且不抛错；密文解不开 → 空串 + 一条 warning；
④ ``TA_VLM_API_KEY`` 落库后，视觉模型服务真的读得到。
"""

from __future__ import annotations

import logging

import pytest

from admin import store
from api.services import auth_service
from api.services import vlm_service
from fusion import db as fusion_db
from fusion.config import loader, registry, runtime

from conftest import temporary_mysql_database

#: 走 ``FusionConfig`` 的五个凭据键（``TA_API_KEY`` 由 ``system_model_key()`` 单独读，
#: ``TA_VLM_API_KEY`` 由视觉模型服务读，都不在 ``FUSION_`` 前缀里）。
FUSION_SECRET_KEYS = (
    "FUSION_TUSHARE_TOKEN",
    "FUSION_WENCAI_COOKIE",
    "FUSION_NOTIFY_WECOM_WEBHOOK",
    "FUSION_DINGTALK_WEBHOOK",
    "FUSION_FEISHU_WEBHOOK",
)
ALL_SECRET_KEYS = FUSION_SECRET_KEYS + ("TA_API_KEY", "TA_VLM_API_KEY")


@pytest.fixture
def db_engine(monkeypatch):
    """运营端密文表与融合层覆盖层落在同一个临时库；环境里的同名键先清掉。"""
    with temporary_mysql_database("cred-db", install_schema=False) as engine:
        store.set_engine(engine)
        store.ensure_schema(engine)
        fusion_db.ensure_schema(registry.DDL, engine)
        fusion_db.set_engine(engine)
        for key in ALL_SECRET_KEYS:
            monkeypatch.delenv(key, raising=False)
        runtime.invalidate_cache()
        try:
            yield engine
        finally:
            runtime.invalidate_cache()
            store.set_engine(None)
            fusion_db.set_engine(None)


def put_secret(engine, key: str, plain: str) -> None:
    store.config_set(
        registry.secret_row(key),
        auth_service.encrypt_secret(plain),
        secret=True,
        engine=engine,
    )


def test_loader_decrypts_every_secret_row(db_engine):
    """库里存了五个凭据 → 一份快照里五个都读到明文。"""
    for index, key in enumerate(FUSION_SECRET_KEYS):
        put_secret(db_engine, key, f"db-value-{index}")

    config = loader.load()

    for index, key in enumerate(FUSION_SECRET_KEYS):
        assert config.get_str(key) == f"db-value-{index}", key


def test_environment_with_the_same_name_is_ignored(db_engine, monkeypatch):
    """.env / 进程环境里的同名键不再进取值链：库里没有就是空串，库里有就只认库。"""
    for key in FUSION_SECRET_KEYS:
        monkeypatch.setenv(key, "env-must-lose")

    empty = loader.load()
    for key in FUSION_SECRET_KEYS:
        assert empty.get_str(key) == "", key

    put_secret(db_engine, "FUSION_NOTIFY_WECOM_WEBHOOK", "db-must-win")
    stored = loader.load()
    assert stored.get_str("FUSION_NOTIFY_WECOM_WEBHOOK") == "db-must-win"
    assert "env-must-lose" not in str(stored.describe())


def test_missing_rows_are_empty_and_do_not_raise(db_engine):
    """库里一行都没有：快照照常加载，凭据是空串，不抛错。"""
    config = loader.load()
    for key in FUSION_SECRET_KEYS:
        assert config.get_str(key) == "", key


def test_broken_cipher_is_empty_with_a_warning(db_engine, caplog):
    """密文解不开按未配置处理：空串 + 一条 warning，不把密文当明文传下去。"""
    store.config_set(
        registry.secret_row("FUSION_TUSHARE_TOKEN"),
        "not-a-fernet-token",
        secret=True,
        engine=db_engine,
    )

    with caplog.at_level(logging.WARNING, logger="fusion.config.loader"):
        config = loader.load()

    assert config.get_str("FUSION_TUSHARE_TOKEN") == ""
    assert "FUSION_TUSHARE_TOKEN" in caplog.text


def test_vlm_key_is_registered_and_readable_after_being_stored(db_engine):
    """TA_VLM_API_KEY 登记为 model 组凭据；落库后视觉模型服务读得到。"""
    assert "TA_VLM_API_KEY" in registry.secret_keys()
    spec = registry.item("TA_VLM_API_KEY")
    assert (spec["group"], spec["secret"], spec["type"], spec["default"]) == ("model", True, "password", "")

    put_secret(db_engine, "TA_VLM_API_KEY", "vlm-db-key")
    runtime.invalidate_cache()

    assert registry.decrypt_secret("TA_VLM_API_KEY") == "vlm-db-key"
    assert vlm_service.get_vlm_config()["api_key"] == "vlm-db-key"


def test_vlm_key_is_not_read_from_the_environment(db_engine, monkeypatch):
    """只有环境变量时按未配置报错：报错文案沿用「配置未完成」。"""
    monkeypatch.setenv("TA_VLM_API_KEY", "env-vlm-key")
    runtime.invalidate_cache()

    with pytest.raises(ValueError) as info:
        vlm_service.get_vlm_config()
    assert "配置未完成" in str(info.value)
