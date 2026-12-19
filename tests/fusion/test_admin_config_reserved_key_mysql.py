"""保留字标识符在真 MySQL 8 上的读数：``admin_config`` 读得回来，行数对得上。

``key`` 是 MySQL 8 的保留字。裸写进语句（``SELECT key, value … WHERE key IN (…)``）
在宽松的库上照跑，到真库就是 1064；而读取侧把异常吞成「按未配置回落下一层」，
于是运营端配置永远读不到、界面上全是默认值——服务 Up、配置静默失效。
这张用例逐条打真库：写几行、读回来、行数必须相等。
"""

from __future__ import annotations

import os

import pytest

needs_mysql = pytest.mark.skipif(
    not os.environ.get("MYSQL_TEST_URL", ""),
    reason="没有 MYSQL_TEST_URL：跳过真 MySQL 的保留字读数，不假装通过",
)

USER_ID = "b1fix11-reserved-user"
PREFIX = "b1fix11."


@needs_mysql
def test_admin_config_rows_read_back_on_mysql(mysql_engine):
    """写 5 行、按前缀读回来必须是 5 行：改前这条 SELECT 直接 1064。"""
    from admin import store

    for index in range(5):
        store.config_set(f"{PREFIX}probe_{index}", f"v{index}", engine=mysql_engine)
    rows = store.config_get_many(PREFIX, engine=mysql_engine)
    assert len(rows) == 5
    assert sorted(rows) == [f"{PREFIX}probe_{index}" for index in range(5)]


@needs_mysql
def test_admin_config_single_key_read_and_delete_on_mysql(mysql_engine):
    """单键读（``WHERE `key` = :key``）与按键删除都要在真库上成立。"""
    from admin import store

    store.config_set(f"{PREFIX}single", "值", engine=mysql_engine)
    assert store.config_get(f"{PREFIX}single", engine=mysql_engine) == "值"
    assert store.config_delete(f"{PREFIX}single", engine=mysql_engine) == 1
    assert store.config_get(f"{PREFIX}single", engine=mysql_engine) is None


@needs_mysql
def test_runtime_layer_reads_admin_config_on_mysql(mysql_engine):
    """运行期配置第一层：改前每次读都 1064 并被吞成「按未配置回落」，这里要求它真取到值。"""
    from admin import store
    from fusion.config import runtime

    store.config_set("sysconfig.MAIL_HOST", "smtp.b1fix11.test", engine=mysql_engine)
    assert runtime.runtime_value(("MAIL_HOST",), "默认值", engine=mysql_engine) == "smtp.b1fix11.test"


@needs_mysql
def test_fusion_config_overlay_reads_back_on_mysql(mysql_engine):
    """覆盖层读（``SELECT `key`, `value` FROM fusion_config``）在真库上要读得回来。"""
    from fusion.config import registry

    registry.save_overrides({f"{PREFIX}overlay": "x"}, engine=mysql_engine)
    assert registry.load_overrides(engine=mysql_engine)[f"{PREFIX}overlay"] == "x"


@needs_mysql
def test_user_pref_read_and_write_on_mysql(mysql_engine):
    """用户层开关读写都碰 ``key`` 这一列：写两次仍然只是一行，读回来是最后一次的状态。"""
    from api.fusion import prefs

    prefs.write_user_pref(USER_ID, "FUSION_ENABLE_PICKER", True, engine=mysql_engine)
    prefs.write_user_pref(USER_ID, "FUSION_ENABLE_PICKER", False, engine=mysql_engine)
    assert prefs._user_layer(USER_ID, engine=mysql_engine) == {"FUSION_ENABLE_PICKER": False}
    prefs.reset_user_pref(USER_ID, "FUSION_ENABLE_PICKER", engine=mysql_engine)
    assert prefs._user_layer(USER_ID, engine=mysql_engine) == {}
