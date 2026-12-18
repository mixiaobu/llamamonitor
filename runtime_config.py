"""
runtime_config.py — 运行时配置管理器（1.5.0 阶段二）。

PUT /api/config 从「只写盘、除 ui.theme 外全部重启生效」升级为
「事务化提交 + 热生效」：

    校验 -> 构建新段对象 -> 原子写盘 -> 原地替换内存段对象
    -> db.retention_seconds 联动 -> 订阅者 apply_config_update(new_cfg, changed)

失败语义（事务性）：
- 校验失败：返回错误，不写盘、不动内存（与旧行为一致）；
- 写盘失败：atomic_write_json 走临时文件 + fsync + os.replace，失败时
  原文件保持不变，内存段对象也不替换（提交中止）；
- 订阅者通知失败：只记日志，不影响提交结果（采集器继续用旧快照跑）。

字段生效分类（classify_changes）：
- hot      后端立即生效——采集器活读 config，或快照属性经
           apply_config_update 刷新（间隔/URL/超时/API Key 等）；
- frontend 前端立即生效——ui.*（下次 loadConfig / 阶段三轮询联动消费）；
- restart  需重启——web.* / database.* / logging.*（服务启动期决定）与
           结构性开关（llama_server.provider、gpu.enabled、
           system.enabled、system.advanced_sensors：循环/探测在启动期构建）。

响应契约（向后兼容 1.4.x）：
    {success, restart_required, changed,
     hot_applied, frontend_applied, restart_fields, hot_failed}
restart_required = bool(restart_fields)。
1.6 #3：hot_failed 报告热生效通知阶段抛异常的订阅者（[{"subscriber","error"}]，
全部成功为空列表）——配置已落盘但该组件运行时未切换，前端不得据此提示"全部生效"。
"""

from __future__ import annotations

import dataclasses
import logging
import re
from typing import Any

from config import (
    AppConfig,
    LoadedConfig,
    _build_app_config,
    atomic_write_json,
    read_raw_config,
    validate_updates,
)

logger = logging.getLogger("llamamonitor.runtime_config")

# 需重启的结构性字段（其余字段默认后端热生效；ui.* 为前端热生效）
_RESTART_FIELDS = frozenset({
    "llama_server.provider",   # 后端探测/采集器类型在启动期决定（build_collector）
    "gpu.enabled",             # GPU 采集循环启动期创建
    "system.enabled",          # 系统采集循环启动期创建
    "system.advanced_sensors", # 传感器 bridge 启动期构建
})
_RESTART_PREFIXES = ("web.", "database.", "logging.")

# AppConfig 的全部段名（dataclasses.fields 动态取，未来加段自动覆盖）
_SECTION_NAMES = tuple(f.name for f in dataclasses.fields(AppConfig))


def classify_changes(changed: list[str]) -> dict[str, list[str]]:
    """把变更字段分为 hot / frontend / restart 三类（返回 dict，键为三类名）。"""
    hot: list[str] = []
    frontend: list[str] = []
    restart: list[str] = []
    for key in changed:
        if key.startswith(_RESTART_PREFIXES) or key in _RESTART_FIELDS:
            restart.append(key)
        elif key.startswith("ui."):
            frontend.append(key)
        else:
            hot.append(key)
    return {"hot": hot, "frontend": frontend, "restart": restart}


class RuntimeConfigManager:
    """
    运行时配置管理器：持有 LoadedConfig（可选 Database），把 PUT /api/config
    的「校验 -> 写盘 -> 内存替换 -> 订阅者通知」收拢为一个事务化 commit()。

    订阅者：实现 apply_config_update(new_cfg: AppConfig, changed: list[str])
    的对象（MetricsCollector / StrataCollector / GpuCollector /
    SystemCollector / HardwareSensorProvider）。add_subscriber 只接受
    具有该方法的对象（hasattr 过滤，注入测试的裸对象不会报错）。
    """

    def __init__(self, loaded: LoadedConfig, db: Any = None) -> None:
        self._loaded = loaded
        self._db = db
        self._subscribers: list[Any] = []

    def add_subscriber(self, obj: Any) -> None:
        """注册热生效订阅者（无 apply_config_update 方法的对象静默忽略）。"""
        if obj is not None and hasattr(obj, "apply_config_update") and obj not in self._subscribers:
            self._subscribers.append(obj)

    @property
    def config(self) -> AppConfig:
        """当前生效配置（与 loaded.config 同一对象；段对象原地替换）。"""
        return self._loaded.config

    def commit(self, payload: dict) -> dict:
        """
        事务化提交配置更新。返回响应 dict（见模块 docstring 的契约）。

        payload 非 dict / 校验失败 -> success=False + error_code/message/field；
        成功 -> success=True + changed/hot_applied/frontend_applied/restart_fields。
        """
        if not isinstance(payload, dict):
            return {
                "success": False,
                "error_code": "CONFIG_VALIDATION_ERROR",
                "message": "请求体必须是 JSON 对象",
                "field": None,
                "changed": [],
            }
        path = self._loaded.path
        existing = read_raw_config(path)
        # 1.3.0：API Key 空值 = 保持不变。设置页密码框默认空白（值只进不落），
        # 直接存空串会在每次保存时静默抹掉已设置的密钥；清空密钥走配置文件。
        ls_upd = payload.get("llama_server")
        if isinstance(ls_upd, dict) and ls_upd.get("api_key") == "":
            del ls_upd["api_key"]
        candidate, changed, errors = validate_updates(existing, payload)
        if errors:
            field = None
            m = re.search(r"Invalid config value ([\w.]+)=", errors[0])
            if m:
                field = m.group(1)
            logger.warning("配置更新被拒绝: %s", errors[0])
            return {
                "success": False,
                "error_code": "CONFIG_VALIDATION_ERROR",
                "message": errors[0],
                "field": field,
                # 事务语义：校验失败 = 什么都没提交（validate_updates 的 changed
                # 是「尝试到的字段」，对外契约统一为 []）
                "changed": [],
            }
        # 防御性重建（validate_updates 内部已校验过；理论不产生新错误）
        new_cfg, build_errors = _build_app_config(candidate)
        if build_errors:
            logger.warning("配置更新被拒绝（重建）: %s", build_errors[0])
            return {
                "success": False,
                "error_code": "CONFIG_VALIDATION_ERROR",
                "message": build_errors[0],
                "field": None,
                "changed": [],  # 事务语义：什么都没提交
            }
        # 1) 先写盘（原子；失败则原文件不变、内存不动，提交中止）
        try:
            atomic_write_json(path, candidate)
        except OSError as exc:
            logger.exception("配置写盘失败（内存配置保持不变）: %r", exc)
            return {
                "success": False,
                "error_code": "CONFIG_WRITE_ERROR",
                "message": f"配置文件写入失败：{exc}",
                "field": None,
                "changed": [],  # 事务语义：写盘失败 = 什么都没提交
            }
        # 2) 原地替换内存段对象（live AppConfig 与各采集器持有的同一对象）
        live = self._loaded.config
        for name in _SECTION_NAMES:
            setattr(live, name, getattr(new_cfg, name))
        # 3) DB 短期保留联动（apply_sample 清理活读 retention_seconds）
        if self._db is not None and "collector.live_retention_hours" in changed:
            try:
                self._db.retention_seconds = float(new_cfg.collector.live_retention_hours) * 3600.0
            except Exception:
                logger.exception("db.retention_seconds 热更新失败（不影响提交）")
        # 4) 订阅者通知（快照属性刷新；单个失败不影响提交与其他订阅者）
        # 1.6 #3：部分应用失败必须 surfaced——hot_failed 记录抛异常的订阅者，
        # 前端 Toast 据此区分"全部生效"与"部分失败"（降为 warn + 组件名单）。
        hot_failed = []
        for sub in self._subscribers:
            try:
                sub.apply_config_update(new_cfg, changed)
            except Exception as exc:
                logger.exception(
                    "配置热生效通知失败（%s，不影响提交）", type(sub).__name__
                )
                hot_failed.append({"subscriber": type(sub).__name__,
                                   "error": str(exc) or type(exc).__name__})
        # 5) 分类 + 日志（不记录配置内容，只记录变更字段，避免敏感值泄漏）
        cls = classify_changes(changed)
        logger.info(
            "Config saved: %d changed field(s): %s",
            len(changed), ", ".join(changed) if changed else "-",
        )
        return {
            "success": True,
            "restart_required": bool(cls["restart"]),
            "changed": changed,
            "hot_applied": cls["hot"],
            "frontend_applied": cls["frontend"],
            "restart_fields": cls["restart"],
            "hot_failed": hot_failed,
        }
