"""
Phase 9 测试：GPU / Server Runtime / MTP 增强 API + GPU CSV + Reset/Clear 扩展
+ MTP per-position 计数生命周期。

覆盖：
1. /api/gpu/status：无 GPU 采集器（gpu=None）/ 有采集器（available + 字段齐全 + 显存百分比）
2. /api/gpu/live：按 UUID 分组；>2000 点时后端 bucket 降采样到 <=2000（值 = 桶内均值）
3. /api/gpu/daily：avg = sum/count（count=0 -> null）；跨日行齐全
4. /api/runtime：字段形状 + capabilities（kv_cache/mtp_positions/gpu 等）
5. /api/mtp：num_drafts（draft sequences）+ positions[].accepted_tokens
6. /api/data/export/gpu_daily.csv：BOM + 列齐全 + 平均值
7. Reset Statistics：删 gpu_samples/gpu_daily/mtp_position_daily，保留 state（含 position baseline）
8. Clear Live：删 gpu_samples，保留 gpu_daily / daily_usage / state
9. MTP position 生命周期：baseline -> delta -> counter 重置 -> position 消失 ->
   新 position 出现 -> Collector 重启（共享 db）不重复计数

项目使用标准库 unittest；不访问真实 llama-server / 真实 GPU / 真实 %LOCALAPPDATA%。
运行：
    python -m unittest discover -s tests
"""

import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from collector import MetricsCollector, parse_metrics
from configutil import loopback_app, make_config
from db import Database
from gpu_collector import GpuCollector, GpuSnapshot
from server import build_app, _gpu_power_total_w

# 1.1.0：20 列 fast query（列序见 gpu_collector.NVSMI_QUERY）
GPU_ROW = ("0, GPU-API-1, Test GPU, 5120, 8192, 77, 58, 58, 240.5, 350.0, 62, "
           "1900, 9501, P0, 3, 16, 4, 16, 566.36, 0x0")


def _gpu_snap(now: float, uuid: str = "GPU-API-1", util: float = 77.0,
              power: float = 240.5, used: float = 5120.0) -> GpuSnapshot:
    return GpuSnapshot(
        timestamp=now, index=0, uuid=uuid, name="Test GPU",
        utilization_percent=util, memory_used_mb=used, memory_total_mb=8192.0,
        temperature_c=58.0, power_draw_w=power, fan_percent=62.0,
        sm_clock_mhz=1900.0, memory_clock_mhz=9501.0,
        pcie_generation=3, pcie_width=16,
    )


def _gpu_collector(cfg, db, row: str = GPU_ROW) -> GpuCollector:
    async def runner(args, timeout):
        return 0, row

    return GpuCollector(cfg, db, runner=runner, timeout_seconds=3.0)


class GpuApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._dbs: list[Database] = []
        self._clients: list[TestClient] = []
        self._patches: list = []
        self._patch = mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp / "lad")})
        self._patch.start()

    def tearDown(self):
        for c in self._clients:
            c.__exit__(None, None, None)
        for p in self._patches:
            p.stop()
        for db in self._dbs:
            try:
                db.close()
            except Exception:
                # 启动失败等场景下连接可能绑在 portal 线程上；尽力关闭
                pass
        self._patch.stop()
        self._tmp.cleanup()

    def _start(self, text: str = "", gpu: GpuCollector | None = "auto",
               offline: bool = False, device_uuids: list | None = None,
               row: str = GPU_ROW):
        """启动应用（metrics 固定文本；gpu='auto' 时创建真实 GpuCollector+假 runner）。

        device_uuids：预置 config.gpu.device_uuids（None = 保持默认空列表 = 全部）。
        row：nvidia-smi 假输出（默认单卡 GPU_ROW；可传多行模拟双卡机器）。
        """
        cfg = make_config()
        cfg.gpu.poll_interval_seconds = 3600.0  # 测试期间周期任务不触发
        if device_uuids is not None:
            cfg.gpu.device_uuids = list(device_uuids)
        db = Database(self.tmp / "gpu.db")
        self._dbs.append(db)
        collector = MetricsCollector(cfg, db)

        # 1.3.3：/slots 不碰真实网络（黑孔每轮 1.5s ConnectTimeout 拖慢套件）
        async def _slots_mock():
            return None

        async def _fetch():
            return parse_metrics(text) if text else None

        collector._fetch_slots = _slots_mock
        collector._fetch_parsed = _fetch

        gpu_obj = None
        if gpu == "auto":
            gpu_obj = _gpu_collector(cfg, db, row=row)
            smi_patch = mock.patch(
                "gpu_collector.find_nvidia_smi", return_value=Path("/fake/nvidia-smi")
            )
            smi_patch.start()
            self._patches.append(smi_patch)

        app = build_app(db, collector, None, gpu_obj)
        client = TestClient(loopback_app(app))  # 修改类 API 要求本地客户端
        client.__enter__()
        self._clients.append(client)
        return client, collector, db, gpu_obj

    def _read_db(self, sql, params=()):
        conn = sqlite3.connect(self.tmp / "gpu.db")
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    # ---------- /api/gpu/status ----------

    def test_status_without_gpu(self):
        client, *_ = self._start(gpu=None)
        r = client.get("/api/gpu/status")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertFalse(d["available"])
        self.assertEqual(d["provider"], "nvidia-smi")
        self.assertEqual(d["gpus"], [])

    def test_status_with_gpu(self):
        client, _, db, gpu = self._start(gpu="auto")
        self.assertTrue(gpu.available)
        r = client.get("/api/gpu/status")
        d = r.json()
        self.assertTrue(d["available"])
        self.assertIsNone(d["reason"])
        self.assertEqual(len(d["gpus"]), 1)
        g = d["gpus"][0]
        self.assertEqual(g["uuid"], "GPU-API-1")
        self.assertEqual(g["index"], 0)
        self.assertEqual(g["name"], "Test GPU")
        self.assertEqual(g["utilization_percent"], 77.0)
        self.assertEqual(g["memory_used_mb"], 5120.0)
        self.assertEqual(g["memory_total_mb"], 8192.0)
        self.assertAlmostEqual(g["memory_usage_percent"], 62.5)
        self.assertEqual(g["power_draw_w"], 240.5)
        self.assertEqual(g["pcie_generation"], 3)
        # detected：nvidia-smi 报告的全集
        self.assertEqual(d["detected"][0]["uuid"], "GPU-API-1")
        self.assertIsNotNone(gpu.last_update)
        # device_uuids 空 = 监控全部：gpu_uuids_monitored 为空列表（前端据此不加"未监控"标记）
        self.assertEqual(d["gpu_uuids_monitored"], [])

    def test_status_filters_unmonitored_gpus(self):
        """device_uuids 只含 GPU-API-1 时，gpus 只列被监控的卡。

        回归（1.1 审计发现）：升级前监控过、后来取消勾选的卡（GPU-API-2）在
        gpu_samples 里留**陈旧**"最新采样"（schema 升级后新列全 NULL），
        /api/gpu/status 若不按 device_uuids 过滤，会把它当"还在监控"展示
        （一整排 -- 的误导卡片）。detected 仍保留 nvidia-smi 全集——它是
        Settings 勾选与"检测到但未监控"标记的数据来源，不能丢。
        """
        # 双卡机器：runner 返回两行（GPU-API-1 + GPU-API-2）
        two_row = GPU_ROW + "\n" + "1, GPU-API-2, Other GPU, 512, 4096, 5, 58, 30, 20.0, 50.0, 30, 1200, 5000, P8, 3, 16, 4, 16, 566.36, 0x0"
        client, _, db, gpu = self._start(gpu="auto", device_uuids=["GPU-API-1"], row=two_row)
        self.assertTrue(gpu.available)
        now = time.time()
        # 陈旧的未监控卡样本（模拟 1.0.x 时期写入：时间很久以前）
        stale = _gpu_snap(now - 30 * 3600, uuid="GPU-API-2", util=5.0, power=20.0, used=512.0)
        client.portal.call(db.save_gpu_samples, [stale])

        d = client.get("/api/gpu/status").json()
        self.assertTrue(d["available"])
        # gpus 只含被监控的卡；陈旧"最新采样"不再出现
        uuids = [g["uuid"] for g in d["gpus"]]
        self.assertEqual(uuids, ["GPU-API-1"])
        self.assertEqual(d["gpu_uuids_monitored"], ["GPU-API-1"])
        # detected 仍是 nvidia-smi 全集（两张卡都在，供 UI 打"未监控"标记）
        det_uuids = [x["uuid"] for x in d["detected"]]
        self.assertEqual(det_uuids, ["GPU-API-1", "GPU-API-2"])

    def test_three_cards_two_v100_plus_t400(self):
        """任务书步骤四「三卡」：2× Tesla V100-PCIE-32GB + 1× NVIDIA T400。
        三张卡全部 detected、全部列出，名称/UUID/显存与 nvidia-smi 行一一对应
        （同名不同 UUID 不合并——按 UUID 去重取最新的语义）。"""
        v100 = "Tesla V100-PCIE-32GB"
        row3 = "\n".join([
            "0, GPU-3CARD-A, " + v100 + ", 1024, 32768, 45, 58, 58, 240.5, 350.0, 62, 1900, 9501, P0, 3, 16, 4, 16, 566.36, 0x0",
            "1, GPU-3CARD-B, " + v100 + ", 2048, 32768, 50, 60, 60, 250.0, 350.0, 65, 1800, 9000, P0, 3, 16, 4, 16, 566.36, 0x0",
            "2, GPU-3CARD-C, NVIDIA T400, 256, 4096, 38, 45, 45, 15.0, 50.0, 40, 1000, 6008, P5, 3, 16, 4, 16, 566.36, 0x0",
        ])
        client, _, db, gpu = self._start(gpu="auto", row=row3)
        self.assertTrue(gpu.available)
        d = client.get("/api/gpu/status").json()
        self.assertTrue(d["available"])
        self.assertEqual([g["uuid"] for g in d["gpus"]],
                         ["GPU-3CARD-A", "GPU-3CARD-B", "GPU-3CARD-C"])
        self.assertEqual([g["name"] for g in d["gpus"]],
                         [v100, v100, "NVIDIA T400"])
        self.assertEqual([g["memory_total_mb"] for g in d["gpus"]],
                         [32768.0, 32768.0, 4096.0])
        # detected 全集也是三张（设置页勾选数据源）
        self.assertEqual(len(d["detected"]), 3)

    def test_redetect_contract_full_uuid_identity_stable(self):
        """v1.7.0 ⑤ 后端契约：重检测流程携带完整 UUID 身份，未变时稳定。

        前端合并前提（settings.js loadGpuDetected/renderGpuDetected）：
        - detected 为 nvidia-smi 全集，每条携带完整 uuid（展示层截 13 字符
          只是显示，checkbox value/合并必须用完整 UUID）+ index + name +
          memory_total_mb，未监控卡也在（前端据此打"未监控"标记）；
        - gpu_uuids_monitored = 已保存 device_uuids（草稿合并基线）；
        - 硬件未变时连续两次检测 detected 完全一致——前端签名守卫
          gpuPickSignature 据此判定"不重建、保留未保存勾选"。
        """
        two_row = GPU_ROW + "\n" + "1, GPU-API-2, Other GPU, 512, 4096, 5, 58, 30, 20.0, 50.0, 30, 1200, 5000, P8, 3, 16, 4, 16, 566.36, 0x0"
        client, _, db, gpu = self._start(gpu="auto", device_uuids=["GPU-API-1"],
                                         row=two_row)
        self.assertTrue(gpu.available)
        d1 = client.get("/api/gpu/status").json()
        # 完整 UUID 身份：detected 全集含两张卡，uuid 未截断
        self.assertEqual([x["uuid"] for x in d1["detected"]],
                         ["GPU-API-1", "GPU-API-2"])
        for entry in d1["detected"]:
            for field in ("index", "uuid", "name", "memory_total_mb"):
                self.assertIn(field, entry, f"detected 条目缺 {field}")
        self.assertEqual(d1["detected"][1]["index"], 1)
        self.assertEqual(d1["detected"][1]["name"], "Other GPU")
        self.assertEqual(d1["detected"][1]["memory_total_mb"], 4096.0)
        # 合并基线：gpu_uuids_monitored = 已保存 device_uuids
        self.assertEqual(d1["gpu_uuids_monitored"], ["GPU-API-1"])
        # 硬件未变 → 重检测稳定：两次 detected 完全一致（前端签名守卫
        # 据此不重建 → 未保存勾选不被覆盖）
        d2 = client.get("/api/gpu/status").json()
        self.assertEqual(d2["detected"], d1["detected"])
        self.assertEqual(d2["gpu_uuids_monitored"], d1["gpu_uuids_monitored"])

    # ---------- /api/gpu/live + 降采样 ----------

    def test_live_grouped_and_downsampled(self):
        client, _, db, _ = self._start(gpu=None)
        now = time.time()
        snaps = [_gpu_snap(now - 5000 + i, util=float(i % 100)) for i in range(5000)]
        client.portal.call(db.save_gpu_samples, snaps)
        r = client.get("/api/gpu/live?minutes=1440")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(len(d["gpus"]), 1)
        pts = d["gpus"][0]["points"]
        self.assertLessEqual(len(pts), 2000)
        self.assertGreater(len(pts), 0)
        self.assertEqual(d["gpus"][0]["uuid"], "GPU-API-1")
        # 降采样值 = 桶内非空均值（第一桶：util 0,1,2 平均 1.0）
        bucket = (5000 + 2000 - 1) // 2000  # = 3
        expected_first = round(sum(float(i % 100) for i in range(bucket)) / bucket, 2)
        self.assertEqual(pts[0]["utilization_percent"], expected_first)
        # 每点带 memory_usage_percent（后端计算）
        self.assertAlmostEqual(pts[0]["memory_usage_percent"], 5120 / 8192 * 100, places=2)

    def test_live_small_no_downsample(self):
        client, _, db, _ = self._start(gpu=None)
        now = time.time()
        client.portal.call(db.save_gpu_samples, [_gpu_snap(now - 10), _gpu_snap(now - 5), _gpu_snap(now)])
        d = client.get("/api/gpu/live?minutes=5").json()
        self.assertEqual(len(d["gpus"][0]["points"]), 3)

    # ---------- 1.5.0 C8：/api/gpu/live 域级新鲜度（8 字段 + 五态） ----------

    def test_live_freshness_fields_and_states(self):
        # gpu="auto" -> interval = cfg.gpu.poll_interval_seconds = 3600（_start 设置）；
        # row="" -> 启动轮解析不到快照（gpu_collector "returned no GPU data"），
        # 库内只有本测试写入的样本（否则启动样本会污染 source_timestamp）
        client, _, db, _ = self._start(gpu="auto", row="")
        now = time.time()
        # 10 秒前 -> fresh（age <= 3x interval）；source_timestamp 必须是真实采样时间
        client.portal.call(db.save_gpu_samples, [_gpu_snap(now - 10)])
        d = client.get("/api/gpu/live?minutes=5").json()
        fr = d["freshness"]
        self.assertEqual(fr["status"], "fresh")
        self.assertAlmostEqual(fr["source_timestamp"], now - 10, delta=5)
        self.assertAlmostEqual(fr["age_ms"], 10000, delta=5000)
        # 统一 8 字段 + status 全在（规格 §218-4）
        for k in ("source_timestamp", "received_at", "last_success_at",
                  "last_attempt_at", "age_ms", "sample_sequence",
                  "consecutive_failures", "last_error", "status"):
            self.assertIn(k, fr)
        self.assertEqual(fr["sample_sequence"], 1)
        self.assertEqual(fr["consecutive_failures"], 0)
        self.assertIsNone(fr["last_error"])

    def test_live_summary_per_gpu(self):
        # B11（1.5.0 阶段四）：/api/gpu/live 每 GPU summary（current/avg/max），
        # 与 /api/system/live 的 _system_live_summary 对称；原始样本上计算
        client, _, db, _ = self._start(gpu="auto", row="")
        client.portal.call(db.save_gpu_samples, [_gpu_snap(time.time() - 10)])
        d = client.get("/api/gpu/live", params={"minutes": 5}).json()
        gpus = d["gpus"]
        self.assertEqual(len(gpus), 1)
        s = gpus[0]["summary"]
        self.assertEqual(set(s), {"utilization", "memory_usage", "temperature",
                                  "power", "fan"})
        self.assertEqual(s["utilization"]["current"], 77.0)
        self.assertEqual(s["utilization"]["avg"], 77.0)
        self.assertEqual(s["temperature"]["current"], 58.0)
        self.assertEqual(s["power"]["max"], 240.5)
        self.assertEqual(s["fan"]["current"], 62.0)

    def test_live_freshness_delayed_and_stale(self):
        client, _, db, _ = self._start(gpu="auto", row="")
        now = time.time()
        # 11 小时前 = 39600s > 10x interval（36000）-> stale
        client.portal.call(db.save_gpu_samples, [_gpu_snap(now - 11 * 3600)])
        d = client.get("/api/gpu/live?minutes=1440").json()
        self.assertEqual(d["freshness"]["status"], "stale")
        # 新样本 5 小时前 = 18000s（3x=10800 < 18000 <= 10x=36000）-> delayed
        client.portal.call(db.save_gpu_samples, [_gpu_snap(now - 5 * 3600)])
        d = client.get("/api/gpu/live?minutes=1440").json()
        self.assertEqual(d["freshness"]["status"], "delayed")

    def test_live_freshness_unavailable(self):
        # 窗口无样本 -> unavailable；source_timestamp/age_ms 不得用当前时间顶替
        # （row="" -> 启动轮不落盘，库内无样本）
        client, _, _, _ = self._start(gpu="auto", row="")
        fr = client.get("/api/gpu/live?minutes=5").json()["freshness"]
        self.assertEqual(fr["status"], "unavailable")
        self.assertIsNone(fr["source_timestamp"])
        self.assertIsNone(fr["age_ms"])

    def test_live_freshness_unknown_without_collector(self):
        # gpu=None（无采集器 -> interval 未知）但有样本 -> unknown
        client, _, db, _ = self._start(gpu=None)
        client.portal.call(db.save_gpu_samples, [_gpu_snap(time.time() - 10)])
        fr = client.get("/api/gpu/live?minutes=5").json()["freshness"]
        self.assertEqual(fr["status"], "unknown")
        self.assertIsNotNone(fr["source_timestamp"])

    # ---------- /api/gpu/daily ----------

    def test_daily_avg_and_none(self):
        client, _, db, _ = self._start(gpu=None)
        today12 = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        yday12 = today12 - timedelta(days=1)
        def save(snaps, **kw):
            # portal.call 不转发 kwargs -> lambda 包装
            return client.portal.call(lambda: db.save_gpu_samples(snaps, **kw))

        # 一次调用 = 一轮采样（每 GPU 一条）：分两轮写入，能量 0.75 + 0.75
        save(
            [_gpu_snap(yday12.timestamp(), util=10.0, power=100.0)],
            energy_wh={"GPU-API-1": 0.75},
            now=today12.timestamp(),
            retention_seconds=None,
        )
        save(
            [_gpu_snap(yday12.timestamp() + 60, util=20.0, power=200.0)],
            energy_wh={"GPU-API-1": 0.75},
            now=today12.timestamp(),
            retention_seconds=None,
        )
        # 今日 GPU-API-1 一条（util 77）
        save([_gpu_snap(today12.timestamp())], now=today12.timestamp() + 1, retention_seconds=None)
        # 今日 GPU-API-2：utilization / power 缺失 -> count=0 -> avg null
        s_none = _gpu_snap(today12.timestamp(), uuid="GPU-API-2")
        s_none.utilization_percent = None
        s_none.power_draw_w = None
        save([s_none], now=today12.timestamp() + 2, retention_seconds=None)

        d = client.get("/api/gpu/daily?days=7").json()
        by_uuid = {g["uuid"]: g for g in d["gpus"]}
        self.assertIn("GPU-API-1", by_uuid)
        # 前日两样本：avg util 15.0 / max 20.0 / avg power 150.0 / energy 1.5
        y_row = next(x for x in by_uuid["GPU-API-1"]["days"] if x["date"] == yday12.strftime("%Y-%m-%d"))
        self.assertEqual(y_row["sample_count"], 2)
        self.assertEqual(y_row["avg_utilization"], 15.0)
        self.assertEqual(y_row["max_utilization"], 20.0)
        self.assertEqual(y_row["avg_power_w"], 150.0)
        self.assertEqual(y_row["max_power_w"], 200.0)
        self.assertAlmostEqual(y_row["energy_wh"], 1.5, places=3)
        # 今日行存在
        t_row = next(x for x in by_uuid["GPU-API-1"]["days"] if x["date"] == today12.strftime("%Y-%m-%d"))
        self.assertEqual(t_row["sample_count"], 1)
        # 全 None GPU：count=0 -> null
        g2 = by_uuid["GPU-API-2"]["days"][0]
        self.assertIsNone(g2["avg_utilization"])
        self.assertIsNone(g2["avg_power_w"])
        self.assertEqual(g2["sample_count"], 1)

    # ---------- /api/runtime ----------

    def test_runtime_shape_and_capabilities(self):
        text = (
            "llamacpp:requests_processing 2\n"
            "llamacpp:requests_deferred 1\n"
            "llamacpp:n_busy_slots_per_decode 2\n"
            "llamacpp:kv_cache_usage_ratio 0.42\n"
            "llamacpp:n_tokens_max 16384\n"
            "llamacpp:n_decode_total 7\n"
            "llamacpp:spec_decode_num_draft_tokens_total 5\n"
            "llamacpp:spec_decode_num_accepted_tokens_total 3\n"
            "llamacpp:spec_decode_num_drafts_total 9\n"
            'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 3\n'
        )
        client, collector, _, gpu = self._start(text=text, gpu="auto")
        d = client.get("/api/runtime").json()
        self.assertTrue(d["server_online"])
        self.assertEqual(d["requests_processing"], 2)
        self.assertEqual(d["requests_deferred"], 1)
        self.assertEqual(d["busy_slots"], 2)
        self.assertEqual(d["n_tokens_max"], 16384)
        self.assertEqual(d["n_decode_total"], 7)
        self.assertAlmostEqual(d["kv_cache_usage_ratio"], 0.42)
        caps = d["capabilities"]
        self.assertTrue(caps["kv_cache"])
        self.assertTrue(caps["mtp"])
        self.assertTrue(caps["mtp_positions"])
        self.assertTrue(caps["requests"])
        self.assertTrue(caps["busy_slots"])
        self.assertTrue(caps["n_tokens_max"])
        self.assertTrue(caps["drafts"])
        self.assertTrue(caps["gpu"])

    def test_runtime_missing_metrics_are_none(self):
        client, _, _, _ = self._start(text="llamacpp:requests_processing 0\n", gpu=None)
        d = client.get("/api/runtime").json()
        self.assertEqual(d["requests_processing"], 0)
        self.assertIsNone(d["kv_cache_usage_ratio"])
        self.assertIsNone(d["n_tokens_max"])
        self.assertFalse(d["capabilities"]["kv_cache"])
        self.assertFalse(d["capabilities"]["mtp_positions"])
        self.assertFalse(d["capabilities"]["gpu"])

    def test_runtime_offline(self):
        client, _, _, _ = self._start(offline=True, gpu=None)
        d = client.get("/api/runtime").json()
        self.assertFalse(d["server_online"])
        self.assertIsNone(d["requests_processing"])

    # ---------- /api/mtp 增强 ----------

    def test_mtp_num_drafts_and_positions(self):
        a = (
            "llamacpp:spec_decode_num_draft_tokens_total 10\n"
            "llamacpp:spec_decode_num_accepted_tokens_total 6\n"
            "llamacpp:spec_decode_num_drafts_total 4\n"
            'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 4\n'
            'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="1"} 1\n'
        )
        b = (
            "llamacpp:spec_decode_num_draft_tokens_total 20\n"
            "llamacpp:spec_decode_num_accepted_tokens_total 10\n"
            "llamacpp:spec_decode_num_drafts_total 7\n"
            'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 8\n'
            'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="1"} 2\n'
        )
        client, collector, db, _ = self._start(text=a, gpu=None)

        async def _fetch_b():
            return parse_metrics(b)

        collector._fetch_parsed = _fetch_b
        client.portal.call(collector.collect_once)

        d = client.get("/api/mtp").json()
        self.assertEqual(d["draft_tokens"], 10)
        self.assertEqual(d["accepted_tokens"], 4)
        self.assertEqual(d["draft"], 10)
        self.assertEqual(d["num_drafts"], 3)
        self.assertEqual(len(d["positions"]), 2)
        self.assertEqual(d["positions"][0]["position"], "0")
        self.assertEqual(d["positions"][0]["accepted_tokens"], 4)
        self.assertEqual(d["positions"][1]["accepted_tokens"], 1)

    # ---------- GPU CSV ----------

    def test_gpu_csv_export(self):
        client, _, db, _ = self._start(gpu=None)
        today12 = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        # 两轮采样，各带能量 1.125
        for offset, util, power in ((0, 50.0, 100.0), (60, 70.0, 150.0)):
            client.portal.call(
                lambda off=offset, u=util, pw=power: db.save_gpu_samples(
                    [_gpu_snap(today12.timestamp() + off, util=u, power=pw)],
                    energy_wh={"GPU-API-1": 1.125},
                    now=today12.timestamp() + off + 120,
                    retention_seconds=None,
                )
            )
        r = client.get("/api/data/export/gpu_daily.csv")
        self.assertEqual(r.status_code, 200)
        body = r.content
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"), "missing UTF-8 BOM")
        text = body.decode("utf-8-sig")
        lines = [ln for ln in text.strip().splitlines() if ln]
        header = lines[0]
        for col in ("date", "gpu_uuid", "gpu_name", "avg_utilization", "max_utilization",
                    "avg_memory_used_mb", "max_memory_used_mb", "avg_temperature",
                    "max_temperature", "avg_power_w", "max_power_w", "energy_wh"):
            self.assertIn(col, header)
        row = lines[1]
        self.assertIn("GPU-API-1", row)
        self.assertIn("60.0", row)      # avg util (50+70)/2
        self.assertIn("70.0", row)      # max util
        self.assertIn("125.0", row)     # avg power (100+150)/2
        self.assertIn("2.25", row)      # energy

    def test_gpu_csv_empty(self):
        client, _, _, _ = self._start(gpu=None)
        r = client.get("/api/data/export/gpu_daily.csv")
        self.assertEqual(r.status_code, 200)
        text = r.content.decode("utf-8-sig")
        self.assertEqual(len(text.strip().splitlines()), 1)  # 只有表头

    # ---------- Reset / Clear 扩展 ----------

    def test_reset_deletes_gpu_tables_keeps_state(self):
        a = (
            "llamacpp:spec_decode_num_draft_tokens_total 10\n"
            "llamacpp:spec_decode_num_accepted_tokens_total 6\n"
            'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 4\n'
        )
        client, collector, db, _ = self._start(text=a, gpu=None)
        now = time.time()
        client.portal.call(db.save_gpu_samples, [_gpu_snap(now)])
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM gpu_samples")[0][0], 1)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM mtp_position_daily")[0][0], 0)  # 首轮 baseline

        async def _fetch_a2():
            return parse_metrics(
                "llamacpp:spec_decode_num_draft_tokens_total 20\n"
                "llamacpp:spec_decode_num_accepted_tokens_total 10\n"
                'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 8\n'
            )

        collector._fetch_parsed = _fetch_a2
        client.portal.call(collector.collect_once)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM mtp_position_daily")[0][0], 1)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM gpu_daily")[0][0], 1)
        # state 中有 position baseline
        self.assertTrue(
            self._read_db(
                "SELECT COUNT(*) FROM state WHERE metric_name LIKE '%llamacpp:spec_decode_num_accepted_tokens_per_pos_total%'"
            )[0][0] >= 1
        )

        r = client.post("/api/data/reset-statistics", json={"confirm": "RESET"})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertTrue(d["success"])
        self.assertEqual(d["gpu_samples_deleted"], 1)
        self.assertEqual(d["gpu_daily_deleted"], 1)
        self.assertEqual(d["mtp_position_deleted"], 1)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM gpu_samples")[0][0], 0)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM gpu_daily")[0][0], 0)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM mtp_position_daily")[0][0], 0)
        # state（含 position baseline）保留
        # 1.6 项1：baseline 键带身份前缀 llama:{identity}:，LIKE 改后缀通配
        self.assertTrue(
            self._read_db(
                "SELECT COUNT(*) FROM state WHERE metric_name LIKE '%llamacpp:spec_decode_num_accepted_tokens_per_pos_total%'"
            )[0][0] >= 1
        )

    def test_clear_live_deletes_gpu_samples_keeps_gpu_daily(self):
        client, _, db, _ = self._start(gpu=None)
        now = time.time()
        client.portal.call(db.save_gpu_samples, [_gpu_snap(now)])
        r = client.post("/api/data/clear-live", json={"confirm": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM gpu_samples")[0][0], 0)
        self.assertEqual(self._read_db("SELECT COUNT(*) FROM gpu_daily")[0][0], 1)  # daily 保留

    # ---------- MTP position 生命周期 ----------

    def test_mtp_position_lifecycle(self):
        """baseline -> delta -> 重置 -> position 消失 -> 新 position -> 重启不重复计数。"""
        base = (
            "llamacpp:spec_decode_num_draft_tokens_total 100\n"
            "llamacpp:spec_decode_num_accepted_tokens_total 60\n"
        )
        # 注意双花括号：str.format 会把单 {position=...} 当成占位符
        p0 = 'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{{position="0"}} {v}\n'
        p1 = 'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{{position="1"}} {v}\n'
        p2 = 'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{{position="2"}} {v}\n'

        rounds = [
            base + p0.format(v=10),                                   # R1：pos0 baseline
            base + p0.format(v=20) + p1.format(v=3),                  # R2：pos0 +10；pos1 baseline
            base + p0.format(v=5) + p1.format(v=1),                   # R3：pos0 重置(5<20 -> delta 5)；pos1 重置(1<3 -> delta 1)
            base + p0.format(v=6) + p2.format(v=2),                   # R4：pos0 +1；pos1 消失；pos2 baseline
            base + p0.format(v=12) + p2.format(v=5),                  # R5：pos0 +6；pos2 +3
        ]
        client, collector, db, _ = self._start(text=rounds[0], gpu=None)
        for text in rounds[1:]:
            async def _fetch(t=text):
                return parse_metrics(t)

            collector._fetch_parsed = _fetch
            client.portal.call(collector.collect_once)

        def pos_sum(pos):
            rows = self._read_db(
                "SELECT accepted_tokens FROM mtp_position_daily WHERE position = ?", (pos,)
            )
            return rows[0][0] if rows else 0

        # pos0：R2 +10，R3 重置后 +5，R4 +1，R5 +6 = 22（R1 只建 baseline 不计）
        self.assertEqual(pos_sum("0"), 22)
        # pos1：R2 baseline，R3 重置后 +1 = 1（R4 起消失，不再增长）
        self.assertEqual(pos_sum("1"), 1)
        # pos2：R4 baseline，R5 +3 = 3
        self.assertEqual(pos_sum("2"), 3)

        # API 返回顺序：position 数值排序
        d = client.get("/api/mtp").json()
        self.assertEqual([p["position"] for p in d["positions"]], ["0", "1", "2"])

        # Collector 重启（新实例共享同一 db）：从 state 恢复 baseline，不重复计数
        old_client = client
        collector2 = MetricsCollector(collector.config, db)

        async def _slots_mock2():
            return None

        async def _fetch_r6():
            return parse_metrics(base + p0.format(v=18) + p2.format(v=9))

        collector2._fetch_slots = _slots_mock2
        collector2._fetch_parsed = _fetch_r6
        old_client.portal.call(collector2.collect_once)

        # R6：pos0 +6（12->18），pos2 +4（5->9）—— 重启不影响
        self.assertEqual(pos_sum("0"), 28)
        self.assertEqual(pos_sum("2"), 7)


class PowerAggregation160Tests(unittest.TestCase):
    """1.6 阶段一·修复8：三卡 fixture（两卡有功耗、一卡 N/A）分层验证 GPU 功耗聚合。

    链路：nvidia-smi 假输出 -> gpu_collector 解析（N/A -> None，_parse_number）
    -> gpu.latest -> _gpu_power_total_w（device_uuids 监控过滤 + 非 null 求和）
    -> /api/gpu/status 与 /api/overview 每卡 sample_timestamp（前端单卡陈旧标注）。
    判定背景：概览"GPU0 39W / GPU1 不可用 / GPU2 181W"而主机摘要 39W——列表源
    （DB 每卡最新）与功耗合计源（live 采集卡）分裂；GPU 列表含 DB-only 陈旧卡
    （种子注入伪影），合计却漏掉未监控过滤（真实缺口）。修复后两源同口径。
    """

    # 20 列 nvidia-smi CSV（列序同 GPU_ROW/NVSMI_QUERY）：
    # idx,uuid,name,mem_used,mem_total,util,mem_ctrl,temp,power_draw,power_limit,
    # fan,sm_clock,mem_clock,pstate,...
    # B 卡 power_draw/power_limit/fan 全 N/A（T400 实机行为：不上报功耗）
    ROW_A = ("0, GPU-PW-A, Test GPU A, 1024, 8192, 50, 40, 55, 100.0, 350.0, 40, "
             "1900, 9501, P0, 3, 16, 4, 16, 566.36, 0x0")
    ROW_B = ("1, GPU-PW-B, Test GPU B, 2048, 4096, 30, 25, 45, N/A, N/A, N/A, "
             "1800, 9000, P0, 3, 8, 4, 8, 566.36, 0x0")
    ROW_C = ("2, GPU-PW-C, Test GPU C, 512, 8192, 20, 30, 50, 50.5, 300.0, 35, "
             "1900, 9501, P0, 4, 16, 8, 16, 566.36, 0x0")
    ROWS_3 = "\n".join([ROW_A, ROW_B, ROW_C])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._dbs: list[Database] = []
        self._clients: list[TestClient] = []
        self._patches: list = []
        self._patch = mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp / "lad")})
        self._patch.start()

    def tearDown(self):
        for c in self._clients:
            try:
                c.__exit__(None, None, None)
            except Exception:
                pass
        for p in self._patches:
            p.stop()
        for db in self._dbs:
            try:
                db.close()
            except Exception:
                pass
        self._patch.stop()
        self._tmp.cleanup()

    def _start(self, device_uuids=None):
        cfg = make_config()
        cfg.gpu.poll_interval_seconds = 3600.0  # 测试期间周期任务不触发
        if device_uuids is not None:
            cfg.gpu.device_uuids = list(device_uuids)
        db = Database(self.tmp / "gpu160.db")
        self._dbs.append(db)
        collector = MetricsCollector(cfg, db)

        async def _slots_mock():
            return None

        async def _fetch():
            return None

        collector._fetch_slots = _slots_mock
        collector._fetch_parsed = _fetch
        gpu_obj = _gpu_collector(cfg, db, row=self.ROWS_3)
        smi_patch = mock.patch(
            "gpu_collector.find_nvidia_smi", return_value=Path("/fake/nvidia-smi")
        )
        smi_patch.start()
        self._patches.append(smi_patch)
        app = build_app(db, collector, None, gpu_obj)
        client = TestClient(loopback_app(app))
        client.__enter__()
        self._clients.append(client)
        return client, db, gpu_obj

    def test_three_card_power_total_excludes_na_card(self):
        """两卡有功耗 + 一卡 N/A：gpu.latest 3 卡，合计 = A+C = 150.5W。"""
        _client, _db, gpu = self._start()
        self.assertTrue(gpu.available)
        self.assertEqual(len(gpu.latest), 3)
        by_uuid = {s.uuid: s.power_draw_w for s in gpu.latest}
        self.assertEqual(by_uuid["GPU-PW-A"], 100.0)
        self.assertIsNone(by_uuid["GPU-PW-B"])  # N/A -> None（不把 'N/A' 传前端）
        self.assertEqual(by_uuid["GPU-PW-C"], 50.5)
        self.assertAlmostEqual(_gpu_power_total_w(gpu), 150.5)

    def test_monitored_filter_keeps_only_selected(self):
        """修复8 真实缺口：device_uuids=[A] -> 合计只含 A（C 有功耗也不计）。"""
        _client, _db, gpu = self._start(device_uuids=["GPU-PW-A"])
        self.assertAlmostEqual(_gpu_power_total_w(gpu), 100.0)

    def test_monitored_filter_only_na_card_gives_none(self):
        """只监控 N/A 卡 -> None（UI "不可用"，不画 0W）。"""
        _client, _db, gpu = self._start(device_uuids=["GPU-PW-B"])
        self.assertIsNone(_gpu_power_total_w(gpu))

    def test_api_payload_per_card_sample_timestamp(self):
        """/api/gpu/status 与 /api/overview：每卡带 sample_timestamp；
        overview gpus 块带 poll_interval_seconds（前端 3×阈值标注用）。"""
        client, _db, _gpu = self._start()
        d = client.get("/api/gpu/status").json()
        self.assertTrue(d["available"])
        self.assertEqual(len(d["gpus"]), 3)
        for g in d["gpus"]:
            self.assertIsNotNone(g["sample_timestamp"], g.get("uuid"))
        ov = client.get("/api/overview").json()
        gpus = ov.get("gpus", {})
        self.assertEqual(gpus.get("count"), 3)
        for g in gpus.get("gpus", []):
            self.assertIsNotNone(g["sample_timestamp"])
        self.assertEqual(gpus.get("poll_interval_seconds"), 3600.0)


if __name__ == "__main__":
    unittest.main()
