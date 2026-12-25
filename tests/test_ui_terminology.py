"""
Phase 16E/16F 测试：UI 术语审计（唯一术语字典 docs/UI_TERMINOLOGY.md 的回归防护）。

扫描范围：static/index.html + static/js/*.js（用户可见文案 + 前端常量）。
不扫描后端 Python（API JSON 字段 / DB 列名 / parser keys 保持不变）。

断言：
- 已废弃术语（旧中文机器翻译感文案 / 开发者内部术语）不再出现；
- 新术语（术语字典规定的名称）确实出现；
- 单位统一为 tok/s。

运行：python -m unittest discover -s tests
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"


def _frontend_blob():
    parts = [(STATIC / "index.html").read_text(encoding="utf-8")]
    for p in sorted((STATIC / "js").glob("*.js")):
        parts.append(p.read_text(encoding="utf-8"))
    return "\n".join(parts)


class UiTerminologyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blob = _frontend_blob()
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_banned_legacy_terms_gone(self):
        """旧术语必须从前端消失（术语字典「废弃」条目）。"""
        banned = [
            "逻辑 Token",
            "提示 Token",
            "草稿序列",
            "服务器运行时",
            "最大 Token 记录",
            "Busy Slots",
            "API 主机",
            "API 端口",
            "Token 丢失？",
            "Token 丢失?",
            "服务器上线",
            "服务器离线",
            "面板刷新间隔",
            "投机解码",
            "轮询间隔",
            "排队（延迟）",
            "忙碌解码槽",
            # 注：「随 Windows 启动」Round-7 §171 起为正式名称（已移入 required）
            "最新 Release",
            "安装模式",
            "清空实时历史",
            "重置所有统计",
            "硬件趋势",
            "利用率 &amp; 显存",
            "利用率 & 显存",
            "不勾选",
            "实时数据保留",
            "默认历史范围",
            "llamacpp 指标",
            "config.json",
            # Round-7 设置/关于精修：旧设置项名称必须消失
            "指标端点路径",
            "连接超时",
            "监听地址",
            "监听端口",
            "登录时自动启动",
            "实时采样保留时长",
            "实时历史保存间隔",
            "基础采集间隔",
            "GPU 采集间隔",
            "历史保留时长",
            "数据库 Schema 版本",
            "复制版本信息",
            "轮转文件保留数",
            "检查数据库完整性",
            "清除实时采样历史",
            # Round 5 推理性能页：旧术语/错误命名必须消失
            "服务器运行状态",
            "推测验证轮次",
            "上下文高水位",
            "平均忙碌 Slot 数",
            "模型与服务",
            "当前 Slot",
            "忙碌 Slot（平均）",
            "Multi-Token 预测",
            "最近 60 分钟",
        ]
        for term in banned:
            self.assertNotIn(term, self.blob, "已废弃术语仍存在：%s" % term)

    def test_log_backup_count_renamed_in_html(self):
        """日志设置的轮转数量术语统一为「轮转文件数量」（§222 冻结）；
        设置 HTML 中不再出现裸「备份数量」（数据页用「保留数量」）。"""
        self.assertIn("轮转文件数量", self.html)
        self.assertNotIn("备份数量", self.html)

    def test_settings_rail_frozen_categories(self):
        """v1.7 Iris：设置场景分组 rail 固定 8 项，顺序冻结
        通用→数据源→检测与采样→推理过程→模型→Strata→GPU→关于
        （Round-7 旧分组 连接/采集/外观/显卡/系统/数据/应用/更新 不得残留为 rail 项）。"""
        html = self.html
        rail = html[html.index('class="settings-rail"'):html.index('class="settings-pane"')]
        # v1.7：rail-item 含 .rail-desc 副标题 span，标签文本取到第一个 < 为止
        cats = re.findall(r'<button class="rail-item"[^>]*data-sec="(\w+)"[^>]*>([^<]+)<', rail)
        self.assertEqual([c[1] for c in cats],
                         ["通用", "数据源", "检测与采样", "推理过程", "模型", "Strata", "GPU", "关于"],
                         "设置场景分组 rail 顺序/名称必须冻结")
        self.assertEqual([c[0] for c in cats],
                         ["general", "source", "detect", "inference", "model", "strata", "gpu", "about"],
                         "设置场景分组 data-sec key 保持稳定（后端/深链接依赖）")
        for legacy in ["服务器", "系统监控", "数据与备份", "连接", "采集", "外观", "显卡", "系统", "数据", "应用", "更新"]:
            for _, label in cats:
                self.assertNotEqual(label, legacy, "rail 残留旧分组名：%s" % legacy)
        # 分组内容标题（v1.7 新增 推理过程/模型/Strata/版本与诊断）
        for title in ["推理服务器", "指标采集", "GPU 监控", "系统监控", "软件更新",
                      "推理过程", "模型", "Strata", "版本与诊断"]:
            self.assertIn(">%s</h2>" % title, html, "设置分区缺少内容标题：%s" % title)

    def test_new_terms_present(self):
        """术语字典规定的新名称必须存在（防误删）。"""
        required = [
            "Token 总量",
            "实际计算 Token",
            "输入 Token",
            "缓存复用 Token",
            "输出 Token",
            "缓存复用率",
            "推测解码",
            "Draft Token 接受率",
            # Round 5 推理性能页产品化：4 个旧术语按新页面语义重命名
            "验证步数",          # 原「推测验证轮次」(MTP 指标)
            "上下文窗口上限",     # 原「上下文高水位」并入
            "平均忙碌 Slot / Decode",  # 原「平均忙碌 Slot 数」(含 Decode 语义)
            "处理中请求",
            "等待中请求",
            "Token 吞吐率",
            "运行时状态",          # 原「服务器运行状态」(推理性能页 Section C)
            "监控历史",
            "采集覆盖率",
            "Token 数据风险",          # Round-6：缺口/风险列统一为「Token 数据风险」
            "GPU 监控",
            "GPU 利用率与显存占用",
            "显存占用",
            "功耗与温度",
            # Round-7 设置/关于精修：术语最终冻结（§222）
            "请求超时",
            "Metrics 路径",
            # 1.3.0：llama-server 地址 -> 服务地址（双后端：llama.cpp / Strata）
            "服务地址",
            "推理后端",
            "指标采样间隔",
            "短期历史保留",
            "界面刷新间隔",
            "默认统计范围",
            "GPU 采样间隔",
            "监控的 GPU",
            "基础采样间隔",
            "历史写入间隔",
            "高级传感器采样间隔",
            "高级硬件传感器",
            "数据库文件",
            "SQLite WAL",
            "自动备份",
            "备份间隔",
            "保留数量",
            "数据维护",
            "危险操作",
            "清空短期历史",
            "重置统计数据",
            "随 Windows 启动",
            "访问范围",
            "端口",
            "日志级别",
            "日志文件上限",
            "轮转文件数量",
            "打开数据目录",
            "打开日志目录",
            "打开备份目录",
            "退出 TokenMonitor",
            "软件更新",
            "自动检查更新",
            "检查间隔",
            "自动下载",
            "当前版本",
            "上次检查",
            "最新版本",
            "更新状态",
            "恢复本页默认",
            "有未保存的更改",
            # 关于页
            "数据库架构版本",
            "数据目录",
            "复制诊断信息",
            "项目与支持",
            "工作方式与隐私",
            "llama.cpp / Strata 本地只读监控工具",
            # Round-5：事件标题从前端 EVENT_TYPE_LABELS 硬编码改为后端
            # server.EVENT_PRESENTATION 统一来源（display_title），前端不再硬编码
            # "llama-server 已连接 / TokenMonitor 启动 / 数据库备份完成 / 数据库迁移"，
            # 其规范名称改由 test_event_titles_canonical（后端）守护。
            "tok/s",
            # Round 5 推理性能页新术语（防误删）
            "模型与运行环境",
            "Slot 监控",
            "活跃 Slot",
            "数据新鲜度",
            "llama.cpp 构建",
            "模型文件大小",
            "已启用",
            "当前序列长度",
            "剩余生成预算",
            "新处理 Prompt",
            "草稿 Token",
        ]
        for term in required:
            self.assertIn(term, self.blob, "新术语缺失：%s" % term)

    def test_event_titles_canonical(self):
        """Round-5：监控事件标题统一由后端 server.EVENT_PRESENTATION 提供
        （/api/events 的 display_title），前端不再硬编码 EVENT_TYPE_LABELS。
        守护规范标题（防误删 / 防回退到前端硬编码旧文案）。"""
        server_py = (ROOT / "server.py").read_text(encoding="utf-8")
        for title in [
            "llama.cpp 服务已恢复",
            "llama.cpp 服务不可达",
            "TokenMonitor 已启动",
            "TokenMonitor 已停止",
            "数据库备份完成",
            "数据库结构已升级",
        ]:
            self.assertIn(title, server_py, "后端事件标题缺失：%s" % title)
        # 前端不再硬编码旧事件标题表（已改为后端 display_title）
        self.assertNotIn("EVENT_TYPE_LABELS", self.blob,
                         "前端不应再硬编码 EVENT_TYPE_LABELS（已改后端统一来源）")

    def test_tps_unit_unified(self):
        """TPS 单位统一 tok/s，不得残留 t/s。"""
        self.assertNotIn(' + " t/s"', self.blob)

    def test_slot_stale_semantics_present(self):
        """Round 5 §127-§133：Slot 空闲时 per-request 字段是上一任务残留，
        绝不当"当前"展示——状态=空闲，per-request 数字（上下文/Prompt/新处理/
        缓存复用/已生成/剩余）一律 "--"；仅 MTP（配置值）保留。
        Active 才展示当前请求数据；当前上下文 = n_prompt_tokens + n_decoded
        （不用 n_prompt_tokens_processed 冒充完整上下文长度）。

        断言 system.js 的新语义（缺一即回退到"旧值冒充当前状态"）：
        1. renderSlotsOnly 用 active = !!s.is_processing 判定状态；
        2. _slotContextCell 空闲返回 F.NA，活跃用 n_prompt_tokens + n_decoded；
        3. per-request 单元格空闲走 F.NA（'--'）；
        4. CSS 定义 .slot-table 紧凑 Table（Desktop）+ 状态 pill。"""
        system_js = (STATIC / "js" / "system.js").read_text(encoding="utf-8")
        self.assertIn("renderSlotsOnly", system_js, "缺少 Slot 监控渲染 renderSlotsOnly")
        self.assertIn("active = !!s.is_processing", system_js, "必须用 !!s.is_processing 判定活跃")
        # 当前上下文 = n_prompt + n_decoded（不是 n_prompt_tokens_processed）
        self.assertIn("_slotContextCell", system_js, "缺少当前上下文单元格函数")
        self.assertIn("n_decoded", system_js, "当前上下文必须用 n_decoded 累加")
        # 空闲 per-request 字段走 F.NA（'--'），不当当前状态
        self.assertIn("F.NA", system_js, "空闲 per-request 字段必须 F.NA（--）")
        # CSS：紧凑 Table + 状态 pill + 当前上下文进度
        pages_css = (STATIC / "css" / "pages.css").read_text(encoding="utf-8")
        self.assertIn(".slot-table", pages_css, "CSS 缺少 .slot-table 样式")
        self.assertIn(".slot-state", pages_css, "CSS 缺少 .slot-state 状态 pill")
        self.assertIn(".slot-ctx", pages_css, "CSS 缺少 .slot-ctx 当前上下文列")

    def test_escattr_escapes_quotes_for_title_attr(self):
        """AUDIT-1.1.1 BUG-1111-002：事件/缺口表 title 属性必须过 escAttr，
        且 escAttr 转义单引号 '->&#39;（否则 title='…' 属性被单引号截断，
        tooltip 残缺 / class 被吞）。"""
        app_js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        # escAttr 定义存在且覆盖 5 字符（含单引号转义）
        self.assertIn("function escAttr(s)", app_js, "缺少模块级 escAttr")
        self.assertIn(".replace(/'/g, \"&#39;\")", app_js, "escAttr 未转义单引号（BUG-002 回退）")
        self.assertIn(".replace(/\"/g, \"&quot;\")", app_js, "escAttr 未转义双引号")
        # 事件表与缺口表的 title 属性都经 escAttr（不能裸拼 reason/detail）
        # Round-6：缺口表 reason 经 reasonTitle 转义（推定/实据分支），事件表 detail 经 rawDetail||detail。
        self.assertIn("escAttr(reasonTitle)", app_js, "缺口表 title 未过 escAttr")
        self.assertIn("escAttr(rawDetail || detail)", app_js, "事件表 title 未过 escAttr")

    def test_mtp_poller_updates_performance_trend(self):
        """AUDIT-1.1.1 BUG-1111-003：MTP 数据必须随轮询更新（不回退）。
        1.5.0 C9 契约变更：/api/mtp 的唯一消费者 renderOvMtpRate 在 ovLoaded
        后丢弃输出（Round-6 起概览 MTP 接受率改由 /api/overview 驱动），故
        "mtp" poller 收敛为 overview 页 bootstrap（visibleOnly:true +
        pages:["overview"]），首载 overview 后 LM.poll.pause("mtp") 停轮询；
        Performance 页 MTP 趋势图由独立的 "mtpRange" poller（refreshMtpRange）
        驱动，1.5.0 A12 起按 state.mtpRange 动态切换间隔（today 2s / 历史 60s）。"""
        app_js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn('LM.poll.register("mtp"', app_js, "缺少 mtp 轮询注册（BUG-003 回退）")
        self.assertIn("run: refreshMtp", app_js, "mtp poller 未绑定 refreshMtp")
        # 1.5.0 C9：bootstrap-only -> 收敛 overview 页 + 隐藏跳过（不再全局空转）
        self.assertIn('visibleOnly: true, pages: ["overview"], run: refreshMtp', app_js,
                      "mtp poller 必须收敛 overview 页且 visibleOnly:true（C9 回退）")
        # 首载 overview 后暂停（renderOvMtpRate 此后丢弃输出，轮询无意义）
        self.assertIn('LM.poll.pause("mtp")', app_js,
                      "refreshOverview 首载后必须 LM.poll.pause(\"mtp\")（C9 回退）")
        # A12：mtpRange 动态间隔（today 2s / 历史 60s）必须存在
        self.assertIn('LM.poll.update("mtpRange"', app_js,
                      "mtpRange 必须按 state.mtpRange 动态切换间隔（A12 回退）")
        # refreshMtp 自身从 /api/mtp 拉数据
        self.assertIn('return api.get("/api/mtp")', app_js, "refreshMtp 未拉 /api/mtp")

    def test_last_update_ticker_removed_121(self):
        """1.2.1：顶部「最后更新 X 秒前」1s ticker 已移除（用户要求去掉）；
        新鲜度由数据本身（最后采样等）表达。同时 5 次连续失败容忍助手
        （LM.poll.streakFail/streakOk）必须在 polling.js 存在并被各采集器使用。"""
        app_js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        polling_js = (STATIC / "js" / "polling.js").read_text(encoding="utf-8")
        self.assertNotIn("updateLastUpdateText", app_js, "1.2.1 应移除 1s 最后更新 ticker")
        self.assertIn("function streakFail", polling_js, "缺少连续失败计数助手 streakFail")
        self.assertIn("streakOk", polling_js, "缺少连续失败清零助手 streakOk")
        self.assertIn('streakFail("status")', app_js, "status 采集未接入 5 次容忍")
        self.assertIn('streakFail("gpu")', app_js, "gpu 采集未接入 5 次容忍")
        system_js = (STATIC / "js" / "system.js").read_text(encoding="utf-8")
        self.assertIn('streakFail("system")', system_js, "system 采集未接入 5 次容忍")

    # ---------- 1.1.4 精修 Round 2：主导航两字 + 顺序 ----------

    def test_sidebar_nav_two_char_in_order(self):
        """§2/§95/§96：Desktop 主导航必须真正渲染两字标签，顺序
        概览→用量→性能→分析→系统→显卡→历史（1.4.0 新增 性能分析 页，
        导航标签两字"分析"；1.1.4 Round 4：桌面侧栏 系统 先于 显卡；
        Mobile 底栏保持 显卡 先于 系统，见 test_mobile_nav_labels_in_order）。"""
        html = self.html
        nav = ["overview", "usage", "performance", "perf", "system", "gpu", "history"]
        # 只取 Desktop navview（mobile-nav 用 .mnav-item 另一套，单独断言）
        navview = html[:html.index('class="mobile-nav"')]
        seq = re.findall(r'data-page="(%s)"' % "|".join(nav), navview)
        # 标签：主导航 nav-label（仅取上面 7 页；设置/关于在底部单独断言）
        labels = [l.strip() for l in re.findall(r'<span class="nav-label">([^<]+)</span>', navview)]
        labels = labels[:len(seq)]
        self.assertEqual(seq, nav, "主导航顺序应为 概览/用量/性能/分析/系统/显卡/历史")
        self.assertEqual(labels, ["概览", "用量", "性能", "分析", "系统", "显卡", "历史"],
                         "主导航标签必须两字且与顺序一致")
        # 底部：设置 / 关于
        self.assertIn('data-page="settings"', html)
        self.assertIn('data-page="about"', html)
        self.assertIn("设置", html)
        self.assertIn("关于", html)

    def test_sidebar_no_legacy_labels(self):
        """§2：旧导航词不再作为 nav-label 出现（标签必须两字）。"""
        navview = self.html[:self.html.index('class="mobile-nav"')]
        labels = re.findall(r'<span class="nav-label">([^<]+)</span>', navview)
        for legacy in ["Token 用量", "推理性能", "GPU", "监控历史"]:
            self.assertNotIn(legacy, labels, "主导航残留旧词：%s（现有：%s）" % (legacy, labels))

    def test_mobile_nav_labels_in_order(self):
        """§3/§98：Mobile Bottom Nav 顺序 概览→用量→性能→显卡→系统（与 Desktop 前五项一致）。"""
        html = self.html
        start = html.index('class="mobile-nav"')
        mnav = html[start:html.index('class="more-sheet"')]
        seq = re.findall(r'data-page="(overview|usage|performance|gpu|system)"', mnav)
        labels = [l.strip() for l in re.findall(r'<span class="mnav-label">([^<]+)</span>', mnav)]
        self.assertEqual(seq, ["overview", "usage", "performance", "gpu", "system"],
                         "Mobile 导航顺序应为 概览/用量/性能/显卡/系统")
        self.assertEqual(labels, ["概览", "用量", "性能", "显卡", "系统"],
                         "Mobile 导航标签必须两字（显卡 而非 GPU）")

    # ---------- 1.1.4 精修 Round 2：术语 / 文案 / 容器布局 ----------

    def test_overview_new_terms_present(self):
        """§18/§26/§50/§53/§66：Overview 新术语必须存在。"""
        html = self.html
        for term in ["主机状态", "组件功耗", "今日采集缺口", "今日采集覆盖率",
                     "数据库状态", "查看监控历史"]:
            self.assertIn(term, html, "缺少新术语：%s" % term)
        # 1.2.1：顶部远程只读 banner 已移除
        self.assertNotIn("远程只读 · 管理操作仅限本机", html)

    def test_overview_legacy_gap_terms_gone(self):
        """Round-6：监测完整性指标规范命名为「今日缺口」（今日口径），历史范围表用
        「采集缺口」；「今日采集缺口」为二者关联表述（概览今日口径）。
        R4 曾要求概览统一为「今日采集缺口」；R6 规格回归「今日缺口」为概览规范词，
        故本测试改为断言 R6 规范词「今日缺口」存在（而非 R4 的断言其消失）。"""
        html = self.html
        self.assertIn("今日缺口", html, "R6 概览监测完整性应使用「今日缺口」")
        self.assertIn("采集缺口", html, "R6 历史范围表应使用「采集缺口」")



    def test_app_js_wal_and_gap_wording(self):
        """§50-§55/§110：WAL 已启用/未启用 + 缺口/损耗新文案必须存在。"""
        app_js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        for term in ["WAL 已启用", "WAL 未启用", "未发现 Token 丢失",
                     "未发现采集缺口",
                     "个可能存在 Token 丢失", "n + \" 个\""]:
            self.assertIn(term, app_js, "缺少新文案：%s" % term)
        # §88/§162：0 缺口时 hint 描述缺口（"未发现采集缺口"），而非损耗
        self.assertIn('gc === 0 ? "未发现采集缺口"', app_js,
                      "0 缺口 hint 应显示「未发现采集缺口」")
        # 不再出现 "WAL ·" 残缺（journal_mode + " · " 旧拼接）
        self.assertNotIn('toUpperCase() + " \\u00B7 "', app_js, "残留 'WAL ·' 旧拼接")

    def test_tps_zero_vs_null_semantics(self):
        """§33/§34/§15：TPS 指标存在且为 0 -> '0 tok/s'；只有 null/缺失 -> '--'。
        修复要点：用 != null 判定（而非 truthy，避免 0 被当成 falsy）。"""
        app_js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn(
            'data.prompt_tps != null ? F.formatTps(data.prompt_tps) + " tok/s"', app_js,
            "Prompt TPS 未用 != null 判定（0 会被误显示为 --）")
        self.assertIn(
            'data.decode_tps != null ? F.formatTps(data.decode_tps) + " tok/s"', app_js,
            "Decode TPS 未用 != null 判定")

    def test_host_grid_container_and_no_ellipsis(self):
        """§20/§21/§24/§25/§31：主机概况主/次值 + 双行 + 无 ellipsis + 容器宽度驱动。"""
        pages_css = (STATIC / "css" / "pages.css").read_text(encoding="utf-8")
        html = self.html
        # 双行（磁盘/网络 ↓/↑）与次值（.stat-sub）结构存在
        self.assertIn('class="stat-value mid host-dual"', html, "缺少磁盘/网络双行结构")
        self.assertIn('id="ovHostDiskR"', html, "缺少磁盘下行(读)")
        self.assertIn('id="ovHostNetW"', html, "缺少网络上行(发)")
        self.assertIn('id="ovHostMemSub"', html, "缺少内存次值(used/total)")
        # host-grid 用 5 列（宽屏），窄屏 3 列；host 数值不 ellipsis
        self.assertIn(".host-grid {", pages_css, "缺少 .host-grid 规则")
        self.assertIn("repeat(5, minmax(0, 1fr))", pages_css, "宽屏主机应为 5 列")
        self.assertIn(".host-grid .stat-value", pages_css, "缺少 host 值样式(应取消 ellipsis)")
        self.assertIn("text-overflow: clip", pages_css, "host 值应 clip 而非 ellipsis")

    def test_today_card_container_query(self):
        """§6/§7/§85/§86：Today Hero 容器驱动（container-type + @container），
        不再用视口 @media(1100) 强制单列。"""
        pages_css = (STATIC / "css" / "pages.css").read_text(encoding="utf-8")
        self.assertIn("container-type: inline-size", pages_css, "缺少容器查询")
        self.assertIn("@container", pages_css, "缺少 @container 规则")
        self.assertIn("repeat(2, minmax(0, 1fr))", pages_css, "Hero 应为 2 列 minmax(0,1fr)")
        # 旧粗暴规则移除：@media(max-width:1099) 不再把 today-hero 降 1fr
        self.assertNotIn(".today-hero, .today-breakdown, .perf-grid { grid-template-columns: 1fr; }",
                         pages_css, "残留旧 @media(1100) 强制单列")

    def test_mobile_no_desktop_scrollbar(self):
        """§62/§63：Mobile 隐藏 10px 桌面滚动条（scrollbar-width:none + webkit 0）。"""
        mobile_css = (STATIC / "css" / "mobile.css").read_text(encoding="utf-8")
        self.assertIn("scrollbar-width: none", mobile_css, "缺少 Mobile 滚动条隐藏")
        self.assertIn(".content::-webkit-scrollbar", mobile_css, "缺少 .content webkit 滚动条隐藏")

    # ---------- Round 3 系统页产品化：术语 / 信息架构 ----------

    def _system_section_html(self):
        html = self.html
        start = html.index('id="page-system"')
        end = html.index('id="page-gpu"')
        return html[start:end]

    def test_system_page_required_terms(self):
        """Round-3 A–I：系统页关键术语必须存在（防误删/回退）。"""
        sys_html = self._system_section_html()
        required = [
            "系统概览",            # A 概览区
            "CPU 利用率",          # 概览项（不是"CPU 负载"）
            "网络吞吐",            # 概览项
            "监测组件功耗",         # 概览项 + 功耗区
            "系统运行时间",         # 概览项
            "逻辑处理器利用率",     # CPU Heat Grid（不是"每核心负载"）
            "当前频率",            # CPU 区（区分 current）
            "基准频率",            # CPU 区（区分 base）
            "接收",                # 网络区（不是"下载"）
            "发送",                # 网络区（不是"上传"）
            "链路速度",            # 网络区
            "今日监测组件能耗（估算）",  # 功耗区（估算标注）
            "整机输入功耗",         # 功耗区
            "硬件传感器",           # 传感器区（不是"高级传感器"）
            "刷新硬件信息",         # 硬件信息区
        ]
        for term in required:
            self.assertIn(term, sys_html, "系统页缺少术语：%s" % term)
        # "未配置"：整机输入功耗无外部源时的展示（在 JS 或 HTML 任一）
        self.assertIn("未配置", self.blob, "缺少整机输入功耗'未配置'展示")

    def test_system_page_banned_terms(self):
        """Round-3：系统页旧/机器翻译感术语必须消失。"""
        sys_html = self._system_section_html()
        # 这些在系统页 section 内不允许出现
        for term in ["CPU 负载", "每核心负载", "墙插功耗", "下载速率", "上传速率"]:
            self.assertNotIn(term, sys_html, "系统页残留旧术语：%s" % term)
        # "高级传感器" 在系统页应改为"硬件传感器"（设置页"高级硬件传感器"是另一处，单独允许）
        self.assertNotIn("高级传感器", sys_html,
                         "系统页应使用'硬件传感器'而非'高级传感器'")

    def test_system_charts_registered(self):
        """Round-3：5 个系统图表（CPU/内存/磁盘/网络/功耗）必须注册到 ensurePageCharts
        且 charts.js 有对应 renderer。"""
        app_js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        charts_js = (STATIC / "js" / "charts.js").read_text(encoding="utf-8")
        # 页面 hook 注册全部 5 个图
        for cid in ["chartSysCpu", "chartSysMem", "chartSysDisk", "chartSysNet", "chartSysPower"]:
            self.assertIn('"' + cid + '"', app_js, "ensurePageCharts 缺少 %s" % cid)
        # charts.js 有 renderer 定义 + 导出
        for fn in ["renderSysCpuChart", "renderSysMemChart", "renderSysDiskChart",
                   "renderSysNetChart", "renderSysPowerChart"]:
            self.assertIn("function " + fn, charts_js, "charts.js 缺少 " + fn)
            self.assertIn(fn + ": " + fn, charts_js, "charts.js 未导出 " + fn)

    def test_system_page_heat_grid_fixed_order(self):
        """Round-3 §60：逻辑处理器 Heat Grid 按固定 CPU Index 顺序（不按利用率重排），
        Cell 显示序号 N + 百分比。断言 system.js 渲染逻辑。"""
        system_js = (STATIC / "js" / "system.js").read_text(encoding="utf-8")
        self.assertIn("renderCoreHeat", system_js, "缺少 Heat Grid 渲染 renderCoreHeat")
        self.assertIn("core-heat-grid", system_js, "Heat Grid 未用 .core-heat-grid")
        # 固定 index 顺序：for i in perCore 顺序渲染（不 sort）
        self.assertIn("for (var i = 0; i < perCore.length; i++)", system_js,
                      "Heat Grid 必须按固定 index 顺序渲染（不重排）")


class PollingV2Phase3ContractTests(unittest.TestCase):
    """1.5.0 阶段三回归防护：页面级任务治理（C3/C9/A12/B4/B13）+ 统一新鲜度
    （C8）的前端契约。静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        cls.nav = (STATIC / "js" / "navigation.js").read_text(encoding="utf-8")
        cls.settings = (STATIC / "js" / "settings.js").read_text(encoding="utf-8")
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_freshness_helper_contract(self):
        # C8：LM.fresh 五态助手（统一 3x/10x 阈值；所有域消费同一判定）
        self.assertIn("LM.fresh = fresh;", self.js)
        self.assertIn('if (ageMs <= iv * 3) return "fresh";', self.js)
        self.assertIn('if (ageMs <= iv * 10) return "delayed";', self.js)
        self.assertIn('return "stale";', self.js)
        self.assertIn('return "unavailable";', self.js)

    def test_gpu_badge_uses_fresh_helper(self):
        # C8：GPU 卡过期徽标收敛 fresh.state（不再有裸 3x 比较）
        self.assertIn("fresh.state(d.stale_seconds", self.js)
        self.assertNotIn("d.stale_seconds > 3 * d.poll_interval_seconds", self.js)

    def test_perf_auto_registration(self):
        # B4：perfAuto = 性能分析页（perf）专属自动刷新（12s；筛选/分页/对比/滚动保留）。
        # 页面名必须是 "perf"（#page-perf，perf.js 数据所在页），不是 "performance"。
        self.assertIn('LM.poll.register("perfAuto", {', self.js)
        self.assertIn('intervalMs: 12000, visibleIntervalMs: 12000, '
                      'visibleOnly: true, pages: ["perf"],', self.js)
        self.assertIn('LM.nav.currentPage() === "perf"', self.js)
        self.assertIn("LM.perf.refreshAuto()", self.js)

    def test_daily_registration_pages(self):
        # 阶段五（轮询去重）：daily 任务收敛为 usage 单页——历史页无 daily* 元素，
        # 其聚合三件套（summary/trend/health）改 applyHistoryRange 10s 节流 +
        # 事件/可见性变化驱动，不再走 2s poller（同端点不重复请求）。
        self.assertIn('intervalMs: 2000, visibleIntervalMs: 2000, '
                      'visibleOnly: true, pages: ["usage"],', self.js)
        # 历史聚合 10s 节流契约（hard 刷新豁免；10s 窗口内切页不重复拉取）
        self.assertIn("if (hard || state.histAggAt <= nowMs)", self.js)
        self.assertIn("state.histAggAt = nowMs + 10000;", self.js)

    def test_config_hot_interval_link(self):
        # 阶段三（配置热生效联动）：设置保存成功后重读 /api/config 并热应用
        # 轮询间隔（ui.refresh_interval_seconds -> 5 个 R 驱动任务；
        # collector.poll_interval_seconds -> state.pollIntervalSec），免刷新页面。
        self.assertIn("async function applyConfigHot()", self.js)
        self.assertIn("applyConfigHot: applyConfigHot", self.js)
        self.assertIn("LM.app.applyConfigHot", self.settings)

    def test_attention_block_wired(self):
        # 阶段四 B1：/api/overview.attention 前端消费——总览页「监测提醒」
        # 区块（默认 hidden）+ renderOvAttention（hidden/无 item 整块隐藏，
        # severity 三档圆点，remaining>0 卡尾提示）+ renderOverview 调用。
        self.assertIn('id="ovAttentionSection" hidden', self.html)
        self.assertIn('id="ovAttentionList"', self.html)
        self.assertIn("function renderOvAttention(att)", self.js)
        self.assertIn("renderOvAttention(d.attention);", self.js)
        self.assertIn('row.className = "attention-item sev-" + sev', self.js)
        self.assertIn("还有 \" + remaining + \" 项提醒", self.js)

    def test_usage_freshness_badge(self):
        # B13：使用页页头新鲜度 badge + 随 /api/status 同步刷新（无新增请求）
        self.assertIn('id="usageFreshness"', self.html)
        self.assertIn("renderUsageFreshness();", self.js)

    def test_navigation_switches_page(self):
        # C3：showPage -> LM.poll.setPage（页面作用域治理的入口）
        self.assertIn("LM.poll.setPage(name);", self.nav)


class Phase4Batch1ContractTests(unittest.TestCase):
    """1.5.0 阶段四首批回归防护：A4 舍入统一 2 位 / A5 今天钳制 /
    A7 系统启动即采 / A9 GPU 传感器归类 / A11 数值回显 _numOr。
    静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.root = STATIC.parent
        cls.server = (cls.root / "server.py").read_text(encoding="utf-8")
        cls.hsp = (cls.root / "hardware_sensor_provider.py").read_text(encoding="utf-8")
        cls.settings = (STATIC / "js" / "settings.js").read_text(encoding="utf-8")
        cls.system = (STATIC / "js" / "system.js").read_text(encoding="utf-8")

    def test_a4_rounding_unified_two_dp(self):
        # A4：缓存复用率四处（slots/overview/usage-summary/range）统一 2 位；
        # :321 功率百分比是不同指标，保留 1 位不在本断言范围。
        self.assertNotIn("round(n_cache / n_prompt * 100.0, 1)", self.server)
        self.assertNotIn("/ denom * 100.0, 1)", self.server)
        self.assertIn("round(n_cache / n_prompt * 100.0, 2)", self.server)
        self.assertIn("/ denom * 100.0, 2)", self.server)

    def test_a5_future_end_clamped_not_400(self):
        # A5：未来 end_date 钳制到服务器 today（跨时区前端滞后不再 400）
        self.assertNotIn('detail="end_date 不能晚于今天"', self.server)
        self.assertIn("end_s = today", self.server)

    def test_a7_system_start_instant_sample(self):
        # A7：系统启动即采一次（与 GPU poll_once 对称；DeadlineScheduler
        # 首轮等一个周期，不补则启动后首个 interval 全 null）
        self.assertIn("await _system_work()", self.server)

    def test_a9_gpu_sensor_own_category(self):
        # A9：GPU 传感器单列 gpu 类，不再混入 storage 计数
        self.assertIn('"storage": 0, "gpu": 0', self.hsp)
        self.assertIn('counts["gpu"] += 1', self.hsp)
        self.assertIn('gpu: "GPU"', self.system)

    def test_a11_settings_numor_guard(self):
        # A11：数值回显 _numOr（显式 0 原样暴露），`|| 默认` 仅留字符串字段
        self.assertIn("function _numOr(v, d)", self.settings)
        self.assertIn('$("setPollInterval").value = _numOr(', self.settings)
        self.assertNotIn(
            '$("setPollInterval").value = (c.collector && c.collector.poll_interval_seconds) || 2;',
            self.settings)


class Issue3PollHotApplyContractTests(unittest.TestCase):
    """1.6 #3 回归防护：hot_failed 上报（runtime_config→settings.js Toast）+
    strata-warm 调度器 set_interval 热更 + 采样间隔语义说明（实时读取/历史写入
    vs 界面刷新）。静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.root = STATIC.parent
        cls.rt = (cls.root / "runtime_config.py").read_text(encoding="utf-8")
        cls.strata = (cls.root / "strata_collector.py").read_text(encoding="utf-8")
        cls.settings = (STATIC / "js" / "settings.js").read_text(encoding="utf-8")
        cls.index = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_hot_failed_reported_in_contract(self):
        # 1.6 #3：hot_failed 进入响应契约；订阅者循环收集异常但不中止提交
        self.assertIn('"hot_failed": hot_failed', self.rt)
        self.assertIn('hot_failed.append({"subscriber": type(sub).__name__,', self.rt)

    def test_strata_warm_scheduler_hot_interval(self):
        # 1.6 #3：apply_config_update 对运行中 strata-warm set_interval 热更；
        # 仅值变化才重锚（同值不推后 deadline）
        self.assertIn('.get("strata-warm")', self.strata)
        self.assertIn("if warm is not None and warm[0].interval != self.interval:", self.strata)
        self.assertIn("warm[0].set_interval(self.interval)", self.strata)

    def test_toast_surfaces_hot_failed(self):
        # 1.6 #3：Toast 在部分失败时不得声称"全部生效"——组件名单 + 降级 warn
        self.assertIn("var hotFailed = data.hot_failed || [];", self.settings)
        self.assertIn("个组件热生效失败（配置已保存，重启后生效）", self.settings)
        self.assertIn('(restartCount > 0 || hotFailed.length > 0) ? "warn" : "ok"', self.settings)

    def test_poll_interval_desc_distinguishes_three_planes(self):
        # 1.6 问题6：说明与实际行为一致——此项=历史落库+Strata 请求采集周期；
        # 实时读取固定 1s、界面刷新另项，均不随此项变化（旧文案误称"驱动实时采样读取"）
        self.assertIn("采集周期与历史落库间隔", self.index)
        self.assertIn("Strata 后端下还按此周期发起 /status、/slots、/health 等请求采集", self.index)
        self.assertIn("实时指标读取固定 1 秒", self.index)
        self.assertIn("界面刷新频率由「界面刷新间隔」决定", self.index)


class Phase4Batch4ContractTests(unittest.TestCase):
    """1.5.0 阶段四批4回归防护：B6 MTP 位置同窗 / B8 多日能耗趋势 /
    B10 MTP 周月粒度 / B14 位置空态文案 / B16 导出入口存在性 /
    A6 网络接口合计 / A8 bridge 缺失因果 / A10 uptime 兜底。
    静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.root = STATIC.parent
        cls.server = (cls.root / "server.py").read_text(encoding="utf-8")
        cls.db = (cls.root / "db.py").read_text(encoding="utf-8")
        cls.hsp = (cls.root / "hardware_sensor_provider.py").read_text(encoding="utf-8")
        cls.app = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        cls.charts = (STATIC / "js" / "charts.js").read_text(encoding="utf-8")
        cls.system = (STATIC / "js" / "system.js").read_text(encoding="utf-8")
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_b6_mtp_position_same_window(self):
        # B6：位置图与 summary 同窗（一次 SQL），响应带窗口天数
        self.assertIn("def get_mtp_position_daily(self, date: str, days: int | None = None)", self.db)
        self.assertIn("GROUP BY position", self.db)
        self.assertIn("position_window_days", self.server)
        self.assertNotIn("for pos, val in db.get_mtp_position_daily(date).items():", self.server)

    def test_b8_multi_day_energy_trends(self):
        # B8：GPU/系统页多日能耗趋势（days=30 + 图表盒 + 渲染函数）
        self.assertIn("function renderEnergyTrendChart", self.charts)
        self.assertIn("renderEnergyTrendChart: renderEnergyTrendChart", self.charts)
        self.assertIn("chartGpuEnergyBox", self.html)
        self.assertIn("chartSysEnergyBox", self.html)
        self.assertIn("renderGpuEnergyTrend", self.app)
        self.assertIn('/api/gpu/daily?days=30', self.app)
        self.assertIn('/api/system/daily?days=30', self.system)

    def test_b10_mtp_week_month_granularity(self):
        # B10：MTP 趋势日/周/月分桶（纯前端，周=周一起始，月=YYYY-MM）
        self.assertIn("function bucketMtpDays", self.app)
        self.assertIn("function _mtpWeekStart", self.app)
        self.assertIn('id="perfMtpGran"', self.html)
        self.assertIn('value: "week", label: "按周"', self.app)
        self.assertIn('value: "month", label: "按月"', self.app)

    def test_b14_mtp_pos_empty_text_range_aware(self):
        # B14：位置空态文案随范围（不再写死"今天"）
        self.assertIn("监控后端在所选范围（MTP 范围）内尚未报告按 Draft 位置的接受数据。", self.charts)

    def test_b16_export_entries_exist(self):
        # B16：性能分析页（导出报告/CSV）与历史页（4 个 CSV）导出入口均在
        self.assertIn('id="perfExportBtn"', self.html)
        self.assertIn('id="perfCsvBtn"', self.html)
        for bid in ("btnExportCsv", "btnExportGpuCsv", "btnExportGapsCsv", "btnExportEventsCsv"):
            self.assertIn('id="%s"' % bid, self.html)

    def test_a6_net_iface_sum_option(self):
        # A6：下拉补「接口合计」选项（sum 分支不再不可达）+ 合计=adapters 求和
        self.assertIn('sumOpt.value = "sum"', self.system)
        self.assertIn("接口合计（全部网卡）", self.system)
        self.assertIn("else if (isSum)", self.system)
        # 历史曲线恒为合计的显性提示（per-NIC 不落库）
        self.assertIn("历史曲线恒为全接口合计", self.system)

    def test_a8_bridge_missing_reason(self):
        # A8：bridge 缺失因果随 snapshot -> /api/system/sensors.reason -> UI
        self.assertIn("self._bridge_reason", self.hsp)
        self.assertIn('"reason": self._bridge_reason', self.hsp)
        self.assertIn('"reason": snap.get("reason")', self.server)
        self.assertIn("raw.reason", self.system)
        self.assertIn("d.reason", self.system)

    def test_a10_uptime_fallback(self):
        # A10：boot_time 缺失时服务端 psutil 实时兜底；前端消费 uptime_seconds
        self.assertIn("1.5.0 A10", self.server)
        self.assertIn("psutil.boot_time()", self.server)
        self.assertIn("_uptime(d.uptime_seconds)", self.system)


class Phase5Batch5ContractTests(unittest.TestCase):
    """1.5.0 阶段五批5回归防护：D2 GPU 落库节流 / D3 GZip / D4 perf-stats 缓存 /
    A13-A17 死代码清理 / A18-A20 端点清理与更新检查周期化。
    静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.root = STATIC.parent
        cls.server = (cls.root / "server.py").read_text(encoding="utf-8")
        cls.gpu = (cls.root / "gpu_collector.py").read_text(encoding="utf-8")
        cls.collector = (cls.root / "collector.py").read_text(encoding="utf-8")
        cls.strata = (cls.root / "strata_collector.py").read_text(encoding="utf-8")
        cls.system = (cls.root / "system_collector.py").read_text(encoding="utf-8")
        cls.hsp = (cls.root / "hardware_sensor_provider.py").read_text(encoding="utf-8")
        cls.config = (cls.root / "config.py").read_text(encoding="utf-8")
        cls.app = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        cls.settings = (STATIC / "js" / "settings.js").read_text(encoding="utf-8")
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_d2_gpu_write_throttle_config(self):
        # D2：GPU 历史写入间隔配置面（dataclass/默认/校验回显/设置 UI）
        self.assertIn("history_interval_seconds: float = 2.0", self.config)
        self.assertIn('"history_interval_seconds": 2,', self.config)
        self.assertIn('"history_interval_seconds": cfg.gpu.history_interval_seconds,', self.server)
        self.assertIn('id="setGpuHistory"', self.html)
        self.assertIn('history_interval_seconds: num("setGpuHistory"),', self.settings)
        self.assertIn('setGpuHistory: { g: "gpu", k: "history_interval_seconds" }', self.settings)

    def test_d2_gpu_collector_throttle_runtime(self):
        # D2：落库节流运行时——能量并入 pending + 到期才写 + 失败回滚 pending
        self.assertIn("self._pending_energy: dict[str, dict[str, float]] = {}", self.gpu)
        self.assertIn("due = (self._last_db_write is None)", self.gpu)
        self.assertIn("self._pending_energy = pending_snapshot", self.gpu)

    def test_d3_gzip_middleware(self):
        # D3：GZip 压缩（大 JSON 响应；>=1KB 才压缩）
        self.assertIn("from starlette.middleware.gzip import GZipMiddleware", self.server)
        self.assertIn("app.add_middleware(GZipMiddleware, minimum_size=1024)", self.server)

    def test_d4_perf_stats_cache(self):
        # D4：/api/perf/stats 5s TTL + 写版本失效（_perf_write_version）
        self.assertIn("_PERF_STATS_CACHE_TTL_S = 5.0", self.server)
        self.assertIn("_perf_write_version", self.server)

    def test_a13_a14_collector_dead_fields_removed(self):
        # A13：TokenCollector 的 _cold_tasks/_cold_inflight 死声明删除；
        # A14：strata 启动补采纳入 _cold_tasks 跟踪（同名字段在 strata 仍活跃）
        self.assertNotIn("self._cold_inflight", self.collector)
        self.assertIn("self._cold_inflight", self.strata)
        self.assertIn("self._cold_tasks.append(", self.strata)

    def test_a15_dead_run_loops_removed(self):
        # A15：SystemCollector/GpuCollector 的 run() 常驻循环删除（全仓无调用者）
        self.assertNotIn("async def run(self)", self.system)
        self.assertNotIn("async def run(self)", self.gpu)
        self.assertIn("await _system_work()", self.server)

    def test_a16_provider_noop_guard_removed(self):
        # A16：_set_state 历史空守卫与 force 参数删除（force 从未改变行为）
        self.assertNotIn("force: bool = False", self.hsp)
        self.assertNotIn('self._set_state("unavailable", force=True)', self.hsp)

    def test_a17_app_js_dead_writes_removed(self):
        # A17：app.js 的 ovKvCache/dqOpenGap 死写入删除（index.html 无对应 id）
        self.assertNotIn("ovKvCache", self.app)
        self.assertNotIn("dqOpenGap", self.app)
        self.assertNotIn("ovKvCache", self.html)

    def test_a18_a19_a20_endpoints_and_update_check(self):
        # A18/A19：/api/strata/uptime 与 /api/range-stats 端点删除；
        # A20：自动更新检查周期化（60s 小步休眠，热改快速生效）
        self.assertNotIn('@app.get("/api/strata/uptime")', self.server)
        self.assertNotIn('@app.get("/api/range-stats")', self.server)
        self.assertIn("await asyncio.sleep(60.0)", self.server)


class Issue7PerfCapabilityContractTests(unittest.TestCase):
    """1.6 #7：perf 端点能力状态 + 前端横幅/轮询裁剪（静态契约）。

    llama.cpp 模式（MetricsCollector 无 server_id）下六个 perf 端点
    不得 500：后端统一 _perf_source() 判能力，前端无能力时只探测
    configs（自愈）并在页顶解释原因——与"请求失败""筛选为空"区分。
    """

    @classmethod
    def setUpClass(cls):
        cls.server = (ROOT / "server.py").read_text(encoding="utf-8")
        cls.js = (STATIC / "js" / "perf.js").read_text(encoding="utf-8")
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_server_capability_helper_and_guards(self):
        self.assertIn("def _perf_source()", self.server)
        self.assertIn('"request_level": True', self.server)
        self.assertIn('"request_level": False', self.server)
        # 六个端点（configs/requests/csv/stats/config-events/config-diff）
        # 都有无身份守卫；docstring 均标注 1.6 #7
        self.assertGreaterEqual(self.server.count("if server_id is None:"), 6)
        self.assertGreaterEqual(self.server.count("1.6 #7"), 6)

    def test_frontend_capability_banner_and_probe_only(self):
        self.assertIn("state.unsupported", self.js)
        self.assertIn("request_level === false", self.js)
        self.assertIn("function renderUnsupported()", self.js)
        self.assertIn('id="perfUnsupported"', self.html)
        # 无能力时手动/自动刷新都只发 configs 探测（两处裁剪）
        self.assertGreaterEqual(self.js.count("state.unsupported ? [loadConfigs()]"), 2)


class PerfRisk1EnergyContractTests(unittest.TestCase):
    """1.6 风险1 回归防护：能效按样本间隔步进积分 + 覆盖/归因门槛，
    替代"近 24h 均值功率 × 报告窗口时长"外推；注释区分显卡能耗/
    组件功耗/整机功耗三种口径。静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (STATIC / "js" / "perf.js").read_text(encoding="utf-8")

    def test_energy_integrates_samples_not_mean_extrapolation(self):
        self.assertIn("function energyEstimate(", self.js)
        self.assertIn("kwh += (p / 1000) * (dt / 3600)", self.js)
        # 旧外推公式必须已移除
        self.assertNotIn("(hw.power.mean / 1000) * (secs / 3600)", self.js)

    def test_energy_gates_coverage_gap_and_attribution(self):
        self.assertIn("ENERGY_GAP_MAX_S = 120", self.js)
        self.assertIn("ENERGY_COVERAGE_MIN = 0.5", self.js)
        self.assertIn("覆盖不足，不估算能效", self.js)
        self.assertIn("整卡功耗无法归因到单个档案", self.js)
        self.assertIn("功率样本间隔不足，无法积分", self.js)

    def test_energy_note_distinguishes_power_scopes(self):
        # 显卡能耗（传感器积分）/ 已监测组件功耗 / 整机功耗（未测）三口径区分
        self.assertIn("显卡功率传感器读数积分", self.js)
        self.assertIn("整机功耗未测量", self.js)
        self.assertIn("组件功耗为另一采集来源", self.js)

    def test_energy_estimate_exported_for_checks(self):
        self.assertIn("_energyEstimate: energyEstimate", self.js)


class PerfRisk2StaleRetentionContractTests(unittest.TestCase):
    """1.6 风险2 回归防护：请求级失败按域保留同筛选上次成功数据 +
    「刷新失败」提示条（时刻/失败域/重试指引），整轮全败只更新提示条
    不动其余 DOM；与 #7 能力横幅（后端无此数据）明确区分。
    静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (STATIC / "js" / "perf.js").read_text(encoding="utf-8")
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_last_good_retention_gated_on_same_filter(self):
        # 失败时仅当用户筛选未变（lastGoodFilterKey === filterKey()）才恢复
        # 旧值，筛选已切换则清空——不展示错筛选数据。qs 字符串不可用：
        # 相对范围的 start 是墙钟派生值，每次调用都变（debug_risk2 实证）
        self.assertIn("lastGoodFilterKey", self.js)
        self.assertIn("function filterKey()", self.js)
        self.assertIn("state.lastGoodFilterKey === filterKey() && state.lastGoodStats", self.js)
        self.assertIn("state.lastGoodStats", self.js)
        self.assertNotIn("lastGoodStatsQs", self.js)

    def test_stats_seq_guard_drops_stale_responses(self):
        # 序号守卫：筛选切换后在途的旧参数响应不再覆盖新值
        self.assertIn("var token = ++state.statsSeq", self.js)
        self.assertIn("if (token !== state.statsSeq) return;", self.js)

    def test_domain_failure_tracking_and_stale_note(self):
        self.assertIn("function markOk(domain)", self.js)
        self.assertIn("function markFailed(domain)", self.js)
        self.assertIn("function renderStaleNote()", self.js)
        self.assertIn("点击\"刷新\"重试", self.js)
        # 能力横幅与失败提示条是两条独立通道
        self.assertIn("function renderUnsupported()", self.js)

    def test_total_failure_preserves_rendered_dom(self):
        # 整轮全败（cycleOk=0 且有失败域）→ 只更新提示条
        self.assertIn("function renderCycle()", self.js)
        self.assertIn("state.cycleOk === 0 && Object.keys(state.failedDomains).length", self.js)

    def test_hardware_404_is_expected_not_failure(self):
        # 非 Strata 后端 404 = 预期"无能力"，静默为空不算失败域
        self.assertIn("err.status === 404", self.js)

    def test_stale_note_element_exists(self):
        self.assertIn('id="perfStaleNote"', self.html)
        # 1.6 步骤三补：能力横幅与失败条必须位于「性能分析」页节（page-perf）——
        # 此前误置「推理性能」页节（page-performance），失败/不支持发生在分析页
        # 时横幅渲染在隐藏节内，用户永远看不到
        perf_seg = self.html.split('id="page-perf"', 1)[1].split("</section>", 1)[0]
        self.assertIn('id="perfStaleNote"', perf_seg)
        self.assertIn('id="perfUnsupported"', perf_seg)
        real_seg = self.html.split('id="page-performance"', 1)[1].split("</section>", 1)[0]
        self.assertNotIn('id="perfStaleNote"', real_seg)
        self.assertNotIn('id="perfUnsupported"', real_seg)

    def test_state_exported_for_checks(self):
        self.assertIn("_state: state", self.js)


class Risk3UsageBadgeContractTests(unittest.TestCase):
    """1.6 风险3 回归防护：用量 badge 证明 usage-summary 请求级成败
    （status 正常 ≠ 图表请求成功；离线+历史可读走 offline 分支），
    非今天范围禁用「按小时」档并说明条件（不再出现"选中按小时却画日图"）。
    静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        cls.components = (STATIC / "js" / "components.js").read_text(encoding="utf-8")
        cls.css = (STATIC / "css" / "components.css").read_text(encoding="utf-8")

    def test_usage_request_level_tracking(self):
        self.assertIn("usageFresh: { ok: false, failedAt: null }", self.js)
        # 成功与失败分支都记录请求级成败并即时刷新 badge
        self.assertIn("state.usageFresh = { ok: true, failedAt: null };", self.js)
        self.assertIn("state.usageFresh = { ok: false, failedAt: Date.now() / 1000 };", self.js)

    def test_badge_failure_branch_between_offline_and_normal(self):
        # 顺序：offline（服务器不可用 · 历史值）→ 请求失败 → 正常新鲜度。
        # 必须在 renderUsageFreshness 函数体内定序——"服务器不可用 · 历史值"与
        # 'if (state.lastUpdateTs == null)' 在同文件的 renderFreshnessBadge
        # （GPU/系统徽标）里也出现，全文 index() 会取到前一个函数的拷贝。
        fn_at = self.js.index("function renderUsageFreshness()")
        body = self.js[fn_at:]
        self.assertIn("服务器不可用 · 历史值", body)
        self.assertIn("用量汇总刷新失败 · ", body)
        self.assertIn("展示上次值", body)
        self.assertIn('if (uf && uf.ok === false && uf.failedAt != null) {', body)
        offline_at = body.index("服务器不可用 · 历史值")
        failed_at = body.index("用量汇总刷新失败")
        normal_at = body.index('if (state.lastUpdateTs == null)')
        self.assertLess(offline_at, failed_at)
        self.assertLess(failed_at, normal_at)

    def test_hour_option_disabled_outside_today(self):
        # 初始绑定：非今天范围禁用小时档 + title 说明条件
        self.assertIn('disabled: state.dailyRangeMode !== "today"', self.js)
        self.assertIn("仅「今天」范围可用", self.js)
        # 范围切换：禁用态跟随
        self.assertIn('setDisabled("hour", mode !== "today")', self.js)

    def test_segmented_supports_disabled(self):
        self.assertIn("if (b.disabled) return;", self.components)
        self.assertIn("b.el.disabled = !!off;", self.components)
        self.assertIn("setDisabled: function (v, off)", self.components)

    def test_disabled_seg_css(self):
        self.assertIn(".seg button:disabled", self.css)
        self.assertIn("cursor: not-allowed", self.css)


class PerfAnalyticsContractTests(unittest.TestCase):
    """1.7 分析页任务书契约：四视图切换/统计条/表格基线/报告真实表格与折叠。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")
        cls.perfjs = (STATIC / "js" / "perf.js").read_text(encoding="utf-8")
        cls.css = (STATIC / "css" / "pages.css").read_text(encoding="utf-8")

    def test_view_containers_and_strip(self):
        for eid in ("perfStatsStrip", "perfViewSeg", "perfViewCompare",
                    "perfViewTimeline", "perfViewRequests", "perfViewReport"):
            self.assertIn(f'id="{eid}"', self.html)
        # 对比节常驻可见（未选满两份时节内引导，而非整节隐藏）
        self.assertIn('<div class="section" id="perfCompareSection">', self.html)
        # 非默认视图 HTML 默认隐藏（JS showView 亦按 state 同步一次）
        self.assertIn('<div class="perf-view" id="perfViewTimeline" hidden>', self.html)
        self.assertIn('<div class="perf-view" id="perfViewRequests" hidden>', self.html)
        self.assertIn('<div class="perf-view" id="perfViewReport" hidden>', self.html)
        # 长表/对比表挂移动端卡片兜底类
        self.assertIn('mobile-card-table" id="perfRequestsWrap"', self.html)
        self.assertIn('mobile-card-table" id="perfEventsWrap"', self.html)
        self.assertIn('mobile-card-table" id="perfCompareWrap"', self.html)

    def test_perf_js_contracts(self):
        for frag in ("function showView", "function renderStatsStrip", "function toggleReq",
                     "function reportHtml", "METRIC_DIR", "CMP_PRIORITY", "data-req-toggle",
                     "data-copy-fp", "table-perf-req", "table-perf-tl", "table-perf-cmp",
                     "table-perf-report", "_showView", "_toggleReq", "_reportHtml",
                     "请求分布（按结束原因）"):
            self.assertIn(frag, self.perfjs, frag)
        # 分析页不再使用 daily-usage 专属 table-daily（固定列宽属于用量页表格）
        self.assertNotIn('class="table-daily"', self.perfjs)

    def test_css_contracts(self):
        for frag in (".perf-view[hidden]", ".perf-stats-strip", ".table-perf td.al",
                     ".perf-req-detail-grid", ".report-collapsible", ".cmp-details"):
            self.assertIn(frag, self.css)


class UsagePageRedesignContractTests(unittest.TestCase):
    """1.7 步骤三用量页契约（任务书 :72-76）：区间标题栏（范围名+天数/连接状态/
    更新时间/完整性独立标注）、术语对齐（输入/缓存复用/输出 Token）、
    "全部/仅计算"切换（缓存复用率≥30%）、日均峰值移图表旁（分母明写）、
    缺口说明行（点击跳监控历史）。静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")
        cls.js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        cls.charts = (STATIC / "js" / "charts.js").read_text(encoding="utf-8")
        cls.css = (STATIC / "css" / "pages.css").read_text(encoding="utf-8")
        # 用量页 HTML 切片（page-usage 到下一页），术语断言只作用于该页
        u0 = cls.html.index('id="page-usage"')
        u1 = cls.html.index('id="page-performance"')
        cls.usage_html = cls.html[u0:u1]

    def test_range_title_bar(self):
        # 任务书 :73：标题栏=范围名+天数；badge/更新时间/完整性独立标注
        for eid in ("usageRangeTitle", "urtUpdated", "urtCoverage", "usageNoteRow"):
            self.assertIn(f'id="{eid}"', self.usage_html)
        self.assertIn('class="usage-range-bar"', self.usage_html)
        self.assertIn('class="urb-meta"', self.usage_html)
        # badge 全文唯一且已移入标题栏（ph-actions 不再承载）
        self.assertEqual(self.html.count('id="usageFreshness"'), 1)
        bar_at = self.usage_html.index('class="urb-meta"')
        badge_at = self.usage_html.index('id="usageFreshness"')
        self.assertLess(bar_at, badge_at)
        # 旧 Section 动作位范围名标签已移除（JS 不再引用）
        self.assertNotIn("sumRangeLabel", self.usage_html)
        self.assertNotIn("sumRangeLabel", self.js)

    def test_usage_terminology_aligned(self):
        # 任务书 :74 + UI_TERMINOLOGY：输入 Token / 缓存复用 Token / 输出 Token
        self.assertNotIn("Prompt Token", self.usage_html)
        self.assertNotIn("生成 Token", self.usage_html)
        for term in ("输入 Token", "缓存复用 Token", "输出 Token", "缓存复用率",
                     "Token 总量", "实际计算"):
            self.assertIn(term, self.usage_html, term)
        # 图表图例与系列名同步（旧名不得残留）
        self.assertNotIn('"Prompt Token"', self.charts)
        self.assertNotIn('"生成 Token"', self.charts)
        self.assertIn('"输入 Token"', self.charts)
        self.assertIn('"输出 Token"', self.charts)
        # 汇总卡构成条图例已删除（段 title 提示代替）
        self.assertNotIn("us-comp-legend", self.usage_html)
        self.assertIn("i.title = pt[2]", self.js)

    def test_chart_mode_toggle(self):
        # 任务书 :75：缓存复用率高（≥30%）时提供"全部 / 仅计算"
        self.assertIn('id="usageChartMode"', self.usage_html)
        self.assertIn("USAGE_CHART_MODE_THRESHOLD = 30", self.js)
        self.assertIn("function syncChartModeToggle", self.js)
        self.assertIn('usageChartMode: "all"', self.js)
        self.assertIn('{ value: "compute", label: "仅计算" }', self.js)
        # 模式传入两张图；compute 口径=输入/输出两段 + tooltip 总量行换名
        # 1.6 阶段三：日图传展开后的 dailyRowsFull（全时间轴），回退原始行
        self.assertIn('charts.renderUsageChart("chartUsageBox", "chartUsage",\n      state.dailyRowsFull || state.dailyData, state.usageChartMode)', self.js)
        self.assertIn('charts.renderUsageHourlyChart("chartUsageBox", "chartUsage", state.todayHourly, state.usageChartMode)', self.js)
        self.assertIn('var computeOnly = mode === "compute";', self.charts)
        self.assertIn("实际计算 Token", self.charts)
        self.assertIn("compute_tokens", self.charts)
        # 1.6 阶段三（任务书：时间轴完整体现所选范围；缺失不填 0）：
        # 日行按 range 全日期展开，缺失日补 _missing 占位；时图扩 0–23 全轴。
        self.assertIn("function expandDailyRowsToRange", self.js)
        self.assertIn("state.dailyRowsFull = expandDailyRowsToRange(", self.js)
        self.assertIn("_missing: true", self.js)
        self.assertIn("未采集数据", self.charts)
        self.assertIn("r._missing ? 0 : r.prompt_tokens", self.charts)
        self.assertIn("for (var _h = 0; _h < 24; _h++)", self.charts)
        self.assertIn("_rowByLabel[hourLabel(h.hour)]", self.charts)

    def test_note_row_and_gap_jump(self):
        # 任务书 :76：缺口/可能损失/口径合并独立说明行；缺口点击跳监控历史
        self.assertIn('id="usageGapNote"', self.usage_html)
        self.assertIn('id="usageLossNote"', self.usage_html)
        self.assertIn("口径：总量=输入+缓存复用+输出；实际计算=输入+输出；复用率分母=输入+缓存复用", self.usage_html)
        self.assertIn("'缺口 ' + F.formatDuration(s.gap_seconds)", self.js)
        self.assertIn('gapNoteBtn.addEventListener("click", function () { LM.nav.showPage("history"); })', self.js)
        # 旧洞察块四格（覆盖率/缺口/损失）已从汇总卡移除
        for gone in ("sumCoverage", "sumGapLoss", 'id="sumGap"'):
            self.assertNotIn(gone, self.usage_html)

    def test_daily_avg_beside_chart_with_denominator(self):
        # 任务书 :76：日均/峰值置于图表旁；日均分母（有效数据天数）明写
        self.assertIn('class="usage-chart-row"', self.usage_html)
        self.assertIn('class="ucr-rail"', self.usage_html)
        self.assertIn('id="sumDailyAvgSub"', self.usage_html)
        self.assertIn("'÷ 有效数据 ' + (s.valid_days != null ? s.valid_days : '--') + ' 天'", self.js)

    def test_freshness_split_annotations(self):
        # 任务书 :73：badge 只承载状态，时间入"数据更新"独立标注；
        # 三分支顺序（离线/请求失败/正常）由 Risk3UsageBadgeContractTests 防护
        self.assertIn('var updEl = $("urtUpdated");', self.js)
        self.assertIn('"数据更新：" + F.formatAgo(ageS)', self.js)
        self.assertIn("（失败）", self.js)
        self.assertIn("'区间完整性：' + F.formatPercent(s.coverage_percent)", self.js)

    def test_css_contracts(self):
        for frag in (".usage-range-bar", ".urb-title", ".urb-meta", ".urb-item",
                     ".usage-chart-row", ".ucr-rail", ".ucr-sub",
                     ".usage-note-row", ".unr-gap.warn", ".unr-loss", ".unr-basis"):
            self.assertIn(frag, self.css, frag)
        # 已删除的旧块不得残留
        self.assertNotIn(".us-comp-legend", self.css)
        self.assertNotIn(".us-insights", self.css)


class PerfPageReorderContractTests(unittest.TestCase):
    """1.6 步骤三性能页契约（任务书 :81「性能」行）：主区先看实时阶段/吞吐/延迟；
    重复的活动请求与排队数字只显示一次（顶部 KPI 唯一展示）；前置的 Strata 专属段
    随 provider 切换显隐。静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")
        cls.js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
        # 性能页 HTML 切片（page-performance 到下一页 page-perf=分析）
        p0 = cls.html.index('id="page-performance"')
        p1 = cls.html.index('id="page-perf"')
        cls.perf_html = cls.html[p0:p1]

    def test_phase_throughput_latency_order(self):
        # 任务书 :81：主区先看实时阶段/吞吐/延迟——G 在 B 前、G2 在 B 后 C 前
        # （以 id 锚定，避免页头说明文字里的「延迟分布」误匹配）
        anchors = ('id="stPhase"', 'id="perfThroughputRange"', 'id="chartLatTrend"',
                   "<!-- C. 运行时状态", 'id="llmSlotList"')
        pos = [self.perf_html.index(a) for a in anchors]
        self.assertEqual(pos, sorted(pos), f"性能页区块顺序应为 {anchors}")
        # 前置段挂 js-strata-only（provider 切换显隐），且恰为两段
        self.assertEqual(self.perf_html.count('class="adv-block js-strata-only"'), 2)
        self.assertIn('<div class="section js-strata-only">', self.perf_html)

    def test_request_numbers_shown_once(self):
        # 任务书 :81：重复的活动请求与排队数字只显示一次——G 段不再有
        # 处理中/等待/活跃 Slot 卡，顶部 KPI 唯一承载
        for gone in ('id="stRunning"', 'id="stWaiting"', 'id="rtSlots"'):
            self.assertNotIn(gone, self.perf_html, gone)
        for keep in ('id="perfProcessing"', 'id="perfQueued"', 'id="perfActiveSlots"'):
            self.assertIn(keep, self.perf_html, keep)
        # KPI tooltip 注明唯一展示与 Strata 数据源优先级
        self.assertIn("本页唯一展示处", self.perf_html)
        # 写入端同步清理：app.js 不再写已删除的 id
        self.assertNotIn('_stText("stRunning"', self.js)
        self.assertNotIn('_stText("stWaiting"', self.js)
        self.assertNotIn('$("rtSlots")', self.js)

    def test_provider_layout_switches_fronted_sections(self):
        # applyProviderLayout 增加 .js-strata-only 循环（前置段不在 #strataOnly 容器内）
        self.assertIn('var strataOnlyEls = document.querySelectorAll(".js-strata-only");', self.js)
        self.assertIn('strataOnlyEls[j].style.display = isStrata ? "" : "none";', self.js)
        # #strataOnly 仍承载 H-K 段（G/G2 已移出）
        self.assertIn('<div id="strataOnly">', self.html)
        so = self.html.index('<div id="strataOnly">')
        self.assertIn("会话缓存与 Draft", self.html[so:so + 400])


class Step3SettingsAboutContractTests(unittest.TestCase):
    """1.6 步骤三设置/关于页契约（任务书 :86-:87）：分类内汇总「即时生效/需重启」；
    保存后显示实际生效项与仍待重启项（字段名级、持久）；关于页版本/更新/诊断入口
    优先，目录/Schema/许可/隐私收纳详情。静态断言（与本文件既有风格一致）。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")
        cls.js = (STATIC / "js" / "settings.js").read_text(encoding="utf-8")
        cls.css = (STATIC / "css" / "pages.css").read_text(encoding="utf-8")

    def test_settings_eff_summary_pipeline(self):
        # 汇总行动态注入（徽标为唯一事实源），initSettings 调用
        self.assertIn("function renderSettingsEffSummary()", self.js)
        self.assertIn('card.querySelectorAll(".eff-badge-hot").length', self.js)
        self.assertIn('card.querySelectorAll(".eff-badge:not(.eff-badge-hot)").length', self.js)
        self.assertIn("renderSettingsEffSummary();", self.js)
        self.assertIn(".settings-eff-summary", self.css)

    def test_save_result_detail_field_names(self):
        # 保存栏明细容器 + 字段名映射（g.k → setting-title 去徽标文本）
        self.assertIn('id="saveResultDetail"', self.html)
        self.assertIn("function renderSaveResultDetail(data)", self.js)
        self.assertIn("function fieldLabelFor(path)", self.js)
        self.assertIn('replace(/\\s*(需重启|即时生效)\\s*$/, "")', self.js)
        # 保存成功路径调用；Toast 计数保留（数量+清单双通道）
        self.assertIn("renderSaveResultDetail(data);", self.js)
        self.assertIn(".save-result-detail", self.css)

    def test_about_entries_priority_and_details(self):
        # 更新入口按钮（关于页 → 设置页 updates 分区）
        self.assertIn('id="btnAboutUpdate"', self.html)
        self.assertIn('bind("btnAboutUpdate", "click"', self.js)
        self.assertIn('goToSection("updates");', self.js)
        # 目录/Schema/安装方式 + 隐私 + 许可收纳进 <details>
        # v1.7：关于页新增「Iris 设计说明」「开源依赖」两个 details（about 页智能体），3 → 5
        self.assertEqual(self.html.count('class="about-details"'), 5)
        self.assertIn("<summary>目录、Schema 与安装方式</summary>", self.html)
        self.assertIn("<summary>工作方式与隐私</summary>", self.html)
        self.assertIn("<summary>许可</summary>", self.html)
        self.assertIn("MIT 许可", self.html)
        # 版本/平台保持顶层优先（不在 details 内）
        p0 = self.html.index('id="page-about"')
        about = self.html[p0:]
        d0 = about.index("<details")
        self.assertLess(about.index('id="aboutVersionRow"'), d0)
        self.assertLess(about.index('id="aboutPlatform"'), d0)
        self.assertIn(".about-details", self.css)


if __name__ == "__main__":
    unittest.main()
