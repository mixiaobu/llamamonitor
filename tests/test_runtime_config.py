# -*- coding: utf-8 -*-
"""
tests/test_runtime_config.py — 1.5.0 阶段二：运行时配置管理器（PUT /api/config
事务化提交 + 热生效）的单元测试。

覆盖：
- 校验失败 / 非 dict payload / 写盘失败的事务性（不写盘不动内存）；
- 成功提交：写盘 + 内存段对象原地替换；
- 生效分类（hot / frontend / restart）；
- api_key 空串语义（保持不变）；
- 订阅者通知（含异常容忍）；
- db.retention_seconds 联动；
- MetricsCollector / StrataCollector 的 apply_config_update 快照刷新
  （strata 的 server_id 随 url 变化——历史行保留旧身份）。

风格与 test_settings_api.py 一致：标准库 unittest + tempfile，不碰真实
%LOCALAPPDATA%\\LlamaMonitor。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import config as cfgmod
from configutil import make_loaded
from runtime_config import RuntimeConfigManager, classify_changes


class RuntimeConfigManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg_file = self.tmp / "config.json"
        # 默认配置落盘（load_config 语义：文件存在且合法）
        self.cfg_file.write_text(
            json.dumps(cfgmod.get_default_config(), ensure_ascii=False),
            encoding="utf-8",
        )
        self.cfg = cfgmod.AppConfig.default()
        self.loaded = make_loaded(self.cfg, self.tmp)
        self.mgr = RuntimeConfigManager(self.loaded, db=None)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 事务性：失败路径 ----

    def test_invalid_value_rejected_no_side_effects(self):
        before = self.cfg_file.read_text(encoding="utf-8")
        result = self.mgr.commit({"collector": {"poll_interval_seconds": 0}})
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "CONFIG_VALIDATION_ERROR")
        self.assertEqual(result["field"], "collector.poll_interval_seconds")
        self.assertEqual(result["changed"], [])
        # 文件与内存都不动
        self.assertEqual(self.cfg_file.read_text(encoding="utf-8"), before)
        self.assertEqual(self.loaded.config.collector.poll_interval_seconds,
                         self.cfg.collector.poll_interval_seconds)

    def test_non_dict_payload_rejected(self):
        for payload in ([], "x", None, 42):
            result = self.mgr.commit(payload)
            self.assertFalse(result["success"], payload)
            self.assertEqual(result["error_code"], "CONFIG_VALIDATION_ERROR")
            self.assertIn("JSON 对象", result["message"])

    def test_write_failure_aborts_commit(self):
        before = self.cfg_file.read_text(encoding="utf-8")
        with mock.patch("runtime_config.atomic_write_json",
                        side_effect=OSError("disk full")):
            result = self.mgr.commit({"collector": {"poll_interval_seconds": 7}})
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "CONFIG_WRITE_ERROR")
        # 原文件不变、内存段不替换
        self.assertEqual(self.cfg_file.read_text(encoding="utf-8"), before)
        self.assertEqual(self.loaded.config.collector.poll_interval_seconds,
                         self.cfg.collector.poll_interval_seconds)

    # ---- 成功路径 ----

    def test_valid_commit_writes_file_and_updates_memory(self):
        result = self.mgr.commit({
            "llama_server": {"url": "http://192.168.1.100:9091"},
            "collector": {"poll_interval_seconds": 10},
        })
        self.assertTrue(result["success"])
        self.assertEqual(result["changed"],
                         ["llama_server.url", "collector.poll_interval_seconds"])
        # 文件更新
        saved = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["llama_server"]["url"], "http://192.168.1.100:9091")
        self.assertEqual(saved["collector"]["poll_interval_seconds"], 10)
        # 内存段对象原地替换（live config 是同一 AppConfig 对象）
        self.assertIs(self.mgr.config, self.loaded.config)
        self.assertEqual(self.loaded.config.collector.poll_interval_seconds, 10)
        self.assertEqual(self.loaded.config.llama_server.url, "http://192.168.1.100:9091")

    def test_classification_hot_frontend_restart(self):
        result = self.mgr.commit({
            "llama_server": {"url": "http://127.0.0.1:1234"},          # hot
            "ui": {"theme": "dark"},                                    # frontend
            "web": {"port": 9100},                                      # restart
        })
        self.assertTrue(result["success"])
        self.assertEqual(result["hot_applied"], ["llama_server.url"])
        self.assertEqual(result["frontend_applied"], ["ui.theme"])
        self.assertEqual(result["restart_fields"], ["web.port"])
        self.assertTrue(result["restart_required"])

    def test_structural_toggles_need_restart(self):
        cls = classify_changes([
            "llama_server.provider", "gpu.enabled", "system.enabled",
            "system.advanced_sensors", "database.path", "logging.level",
            "gpu.poll_interval_seconds", "perf.retention_days",
        ])
        self.assertEqual(sorted(cls["restart"]), [
            "database.path", "gpu.enabled", "llama_server.provider",
            "logging.level", "system.advanced_sensors", "system.enabled",
        ])
        self.assertEqual(sorted(cls["hot"]),
                         ["gpu.poll_interval_seconds", "perf.retention_days"])
        self.assertEqual(cls["frontend"], [])

    def test_api_key_empty_string_keeps_secret(self):
        # 先设置真实密钥
        r1 = self.mgr.commit({"llama_server": {"api_key": "sk-test-123"}})
        self.assertTrue(r1["success"])
        self.assertIn("llama_server.api_key", r1["hot_applied"])
        # 空串 = 保持不变（设置页密码框默认空白的语义）
        r2 = self.mgr.commit({"llama_server": {"api_key": ""}})
        self.assertTrue(r2["success"])
        self.assertNotIn("llama_server.api_key", r2["changed"])
        saved = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["llama_server"]["api_key"], "sk-test-123")
        self.assertEqual(self.loaded.config.llama_server.api_key, "sk-test-123")

    # ---- 订阅者 ----

    def test_subscribers_notified_and_tolerated(self):
        calls: list[tuple] = []

        class GoodSub:
            def apply_config_update(self, new_cfg, changed):
                calls.append(("good", changed))

        class BadSub:
            def apply_config_update(self, new_cfg, changed):
                raise RuntimeError("boom")

        self.mgr.add_subscriber(GoodSub())
        self.mgr.add_subscriber(BadSub())
        self.mgr.add_subscriber(object())   # 无 apply_config_update -> 静默忽略
        self.mgr.add_subscriber(None)       # None -> 静默忽略
        self.assertEqual(len(self.mgr._subscribers), 2)

        result = self.mgr.commit({"collector": {"poll_interval_seconds": 5}})
        # BadSub 抛异常不影响提交，GoodSub 正常收到
        self.assertTrue(result["success"])
        self.assertEqual(calls, [("good", ["collector.poll_interval_seconds"])])
        # 1.6 #3：hot_failed 精确报告失败订阅者；全部成功路径为空列表
        # （前端据此不得声称"全部生效"）
        self.assertEqual(result["hot_failed"],
                         [{"subscriber": "BadSub", "error": "boom"}])
        good_mgr = RuntimeConfigManager(self.loaded, db=None)
        good_mgr.add_subscriber(GoodSub())
        ok = good_mgr.commit({"collector": {"poll_interval_seconds": 4}})
        self.assertTrue(ok["success"])
        self.assertEqual(ok["hot_failed"], [])

    def test_db_retention_linkage(self):
        db = SimpleNamespace(retention_seconds=48 * 3600.0)
        mgr = RuntimeConfigManager(self.loaded, db=db)
        result = mgr.commit({"collector": {"live_retention_hours": 24}})
        self.assertTrue(result["success"])
        self.assertEqual(db.retention_seconds, 24 * 3600.0)
        # 未改该字段则不动
        mgr.commit({"collector": {"poll_interval_seconds": 3}})
        self.assertEqual(db.retention_seconds, 24 * 3600.0)


class CollectorApplyConfigUpdateTests(unittest.TestCase):
    """apply_config_update 快照刷新（经 manager 订阅通知路径）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg_file = self.tmp / "config.json"
        self.cfg_file.write_text(
            json.dumps(cfgmod.get_default_config(), ensure_ascii=False),
            encoding="utf-8",
        )
        self.cfg = cfgmod.AppConfig.default()
        self.loaded = make_loaded(self.cfg, self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def test_metrics_collector_snapshot_refresh(self):
        from collector import MetricsCollector

        collector = MetricsCollector(self.cfg, db=None)

        # 1.6 项6：apply_config_update 改走 set_interval（唤醒+重锚），fake 需同名方法
        class _FakeWarm:
            def __init__(self, iv):
                self.interval = iv
                self.calls = []
            def set_interval(self, v):
                self.calls.append(float(v))
                self.interval = float(v)

        collector._warm_sched = _FakeWarm(collector.interval)
        mgr = RuntimeConfigManager(self.loaded, db=None)
        mgr.add_subscriber(collector)

        result = mgr.commit({
            "llama_server": {
                "url": "http://10.0.0.5:8080",
                "metrics_path": "/custom-metrics",
                "timeout_seconds": 9,
                "api_key": "sk-new",
            },
            "collector": {"poll_interval_seconds": 4},
        })
        self.assertTrue(result["success"])
        # __init__ 期快照属性全部刷新
        self.assertEqual(collector.interval, 4)
        self.assertEqual(collector.timeout, 9)
        self.assertEqual(collector.api_key, "sk-new")
        self.assertEqual(collector.metrics_url, "http://10.0.0.5:8080/custom-metrics")
        self.assertEqual(collector._gaps.interval, 4)
        self.assertEqual(collector._warm_sched.interval, 4)
        # config 重绑为 new_cfg（内容与共享 AppConfig 一致；管理器已在
        # live 对象上原地替换段，二者内容等价——不强制对象同一）
        self.assertEqual(collector.config, self.loaded.config)

    def test_strata_collector_snapshot_refresh_and_server_id(self):
        from strata_collector import StrataCollector
        from strata_parser import server_identity

        collector = StrataCollector(self.cfg, db=None)
        old_server_id = collector.server_id
        mgr = RuntimeConfigManager(self.loaded, db=None)
        mgr.add_subscriber(collector)

        result = mgr.commit({
            "llama_server": {"url": "http://10.0.0.5:8080"},
            "collector": {"poll_interval_seconds": 6},
        })
        self.assertTrue(result["success"])
        self.assertEqual(collector.interval, 6)
        self.assertEqual(collector.base_url, "http://10.0.0.5:8080")
        self.assertEqual(collector.metrics_url, "http://10.0.0.5:8080/metrics")
        # url 变化 -> server_id 更换（新样本归新身份，历史行保留旧身份）
        self.assertNotEqual(collector.server_id, old_server_id)
        self.assertEqual(collector.server_id,
                         server_identity("http://10.0.0.5:8080"))
        self.assertEqual(collector._gaps.interval, 6)

    def test_strata_poll_interval_hot_change_calls_set_interval(self):
        # 1.6 #3：poll_interval 热改——运行中的 strata-warm 调度器经 set_interval
        # 热更（唤醒旧等待+重锚新周期）；strata-hot 固定间隔不动；同值再提交
        # 不重锚（deadline 不被推后）。
        from strata_collector import StrataCollector

        collector = StrataCollector(self.cfg, db=None)

        class FakeWarmSched:
            def __init__(self, interval):
                self.interval = float(interval)
                self.calls = []
            def set_interval(self, v):
                self.calls.append(float(v))
                self.interval = float(v)

        warm = FakeWarmSched(99.0)   # 与任何默认值不同：首次提交必须重锚
        hot = FakeWarmSched(1.0)
        collector._scheds = {"strata-warm": (warm, None), "strata-hot": (hot, None)}
        mgr = RuntimeConfigManager(self.loaded, db=None)
        mgr.add_subscriber(collector)

        result = mgr.commit({"collector": {"poll_interval_seconds": 3}})
        self.assertTrue(result["success"])
        self.assertEqual(warm.calls, [3.0])
        self.assertEqual(hot.calls, [])

        again = mgr.commit({"collector": {"poll_interval_seconds": 3}})
        self.assertTrue(again["success"])
        self.assertEqual(warm.calls, [3.0])   # 同值不重锚


if __name__ == "__main__":
    unittest.main()
