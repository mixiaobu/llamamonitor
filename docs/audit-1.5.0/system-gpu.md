# TokenMonitor v1.5.0 阶段一审计 — 系统页 #page-system + 显卡页 #page-gpu 完整盘点
（audit-system-gpu 子代理最终报告，2026-12-17 13:44 送达；取代早先草稿——草稿的 index.html 行号有误，本份行号已对照 index.html 实测核实：系统页 1051-1318、显卡页 1320-1427）

**重要前提更正**：任务书称 GPU 链路为 "pynvml→gpu_collector"——**代码并非如此**。gpu_collector.py:5-7 明确 "数据只来自系统 NVIDIA 驱动自带的 nvidia-smi.exe（不打包进程序、不装 pynvml）"；全仓库无 pynvml import（仅 gpu_collector.py:5 注释提及）。实际链路：nvidia-smi.exe 子进程 → CSV 解析。查找顺序 PATH（shutil.which，gpu_collector.py:144）→ 驱动标准路径 C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe（gpu_collector.py:123 NVSMI_FALLBACK_PATH）。

版本 1.4.2。缩写：app.js=static/js/app.js，index.html=static/index.html，system_collector.py/gpu_collector.py/strata_collector.py/collector.py 为同名根文件，db.py、server.py、charts.js、settings.js、polling.js、api.js 同名。

## 1. 功能清单表

### 系统页（HTML：static/index.html:1051-1318；渲染：static/js/system.js 795 行全读）

| # | 用户可见功能 | API | 采集链路 | DB 表.字段 | 渲染函数 | 状态 |
|------|---|---|---|---|---|---|
| S1 | 概览 6 卡（CPU/内存/磁盘R+W/网络R+W/组件功耗/Uptime，index.html:1060-1098） | GET /api/system/status（server.py:1758-1830） | SystemCollector.poll_once_async（system_collector.py:452）← _sample_psutil psutil（:414，to_thread）← server.py:_system_periodic（server.py:892-915） | system_samples（db.py:294-310，每 history_interval 落库 :643-646） | system.js refreshStatus :86-154 | ✅（Uptime 例外见 S2） |
| S2 | Uptime 卡（sysUptime） | 无独立 API | 前端用 inventory.boot_time 客户端计算 | 无 | system.js _uptime :155-157（uptimeSecs :56） | ⚠️ CIM 刷新失败时显示 --，与服务进程 uptime 无关 |
| S3 | CPU 区：使用率/当前频率+基频/温度/封装功耗（index.html:1100-1140） | /api/system/status cpu 块（server.py:1791-1800，含 base_frequency_mhz Round-3） | 同 S1；频率 current/base 区分 :1795-1797 | system_samples.cpu_frequency_mhz 等 | system.js refreshStatus（sysCpuFreq/sysCpuFreqBase/sysCpuTemp/sysCpuPower） | ✅ |
| S4 | CPU 核心热力图（per-core，index.html:1128-1138 details） | /api/system/status cpu.per_core_percent（server.py:1794，live-only） | psutil percpu；**不落库**（system_samples 无 per-core 列） | 无（live ring 150 ≈ 2s×150=5min，system_collector.py:43 LIVE_RING_MAX、:233） | system.js renderCoreHeat :541-576（_heatClass :577-583：≥95 hot/≥60 high/≥25 med） | ✅ 设计如此，但刷新页面即丢历史 |
| S5 | 内存区 + 图表（index.html:1142-1175） | /api/system/status memory + /api/system/live（server.py:1832-1860） | 同 S1（Windows Available 语义 used=total-available，server.py:1784-1788） | system_samples.memory_* | system.js + charts.renderSysMem | ✅ |
| S6 | 磁盘 R/W bps + 图表（index.html:1177-1193） | 同 S5 | psutil disk_io_counters（system_collector.py:429） | system_samples.disk_read_bps/write_bps | system.js + charts | ✅ |
| S7 | 磁盘卷容量列表（vram-bar） | /api/system/inventory（server.py:1926-1951） | SystemCollector.refresh_inventory（CIM/PowerShell，to_thread + 60s 节流，server.py:1932-1949） | 无（静态库存，启动读一次 server.py:870-874） | system.js renderDiskCapacity :461-500（free<15% 黄 <5% 红 :489） | ✅ |
| S8 | 网络 R/W + 接口选择器 + 图表（index.html:1195-1234） | /api/system/status network（server.py:1811-1818）+ /api/system/network-interfaces（server.py:1862-1886）+ /api/system/live | psutil net_io_counters；默认接口识别则按接口速率，否则全 NIC 合计（system_collector.py:519-557，_default_network_interface :576） | system_samples.network_rx/tx_bps（**单值列，不区分 NIC**；network_interface live-only :176） | system.js refreshNetworkInterfaces :215-223、_buildNetIfaceSelect :224-245、_renderNetIface :249-280 | ⚠️ 选择器只影响 live 显示；历史不可按 NIC 重切；"接口合计"选项缺失（见缺陷 D2） |
| S9 | 功耗与能耗区（组件合计/CPU/GPU/墙插/今日能耗 + 图表，index.html:1236-1275） | /api/system/status power（server.py:1819-1828）+ /api/system/daily（server.py:1888-1924） | 组件合计=API 层 CPU package+全部 GPU 求和（server.py:1777-1781，null≠0）；GPU 功耗注入：gpu.latest 求和→system.set_gpu_power_total（server.py:897-899→system_collector.py:344-346）；CPU 能耗梯形积分 _cpu_energy_delta（system_collector.py:358-383，跨午夜分割 :385-410） | system_daily.cpu_energy_wh/monitored_component_energy_wh（仅 CPU 部分；GPU 能量在 API 层加 gpu_daily，server.py:1895-1904） | system.js refreshStatus 功耗区 + refreshDaily :203-212（sysEnergyToday=monitored_component_energy_wh） | ✅ 墙插恒 null（见 D12） |
| S10 | 历史趋势 5 图（15m/1h/6h/24h，index.html 各 chart box；range 段 system.js:743-751） | /api/system/live?minutes&max_points（server.py:1832-1860；后端 bucket 降采样 _downsample server.py:191 + summary :230） | 同 S1 | system_samples 全数值列 | system.js refreshLive :187-200（_rangePoints :181-186：≤60min→900/≤360→1200/else 1500 点）→ charts.renderSysCpu/Mem/Disk/Net/Power | ✅ |
| S11 | 高级硬件传感器（温度/功耗/主板/风扇 + 全部传感器表，index.html:1277-1294） | GET /api/system/sensors（server.py:1953-1994；state=available/partial/unavailable；fans 含 control_percent；counts） | hardware_sensor_provider（LHM bridge，见 §2）；注入 SystemCollector.set_advanced_sensor_values（server.py:901-908） | **不落库**（live-only；仅 CPU 功耗进 energy 积分） | system.js refreshSensors :285-326、_renderSensors :349-395、_sensorTable :420-431 | ✅（bridge 缺失降级见 D6） |
| S12 | 硬件信息（OS/主板/BIOS/RAM/磁盘/BootTime + 手动刷新按钮，index.html:1296-1317） | /api/system/inventory（manual=true 重读，60s 节流 server.py:1940-1949） | refresh_inventory CIM 子进程 | 无 | system.js refreshInventory :522-534、renderHardwareInfo :501-521（多路 socket>1 才显示 :513） | ✅ |
| S13 | Settings 页传感器分类计数（CPU/主板/散热/存储） | /api/system/sensors counts | provider _rebuild_fans_and_counts | 无 | system.js _renderSettingsSensorList :432-458；settings.js:732-738 复用 refreshSensors | ⚠️ GPU 传感器被计入"存储"类（hardware_sensor_provider.py:430-431，见 D8） |

### 显卡页（HTML：static/index.html:1320-1427；渲染：static/js/app.js GPU 段，**不在 system.js**）

| # | 用户可见功能 | API | 采集链路 | DB 表.字段 | 渲染函数 | 状态 |
|---|---|---|---|---|---|---|
| G1 | GPU 概览卡（利用率/显存 GiB+bar/温度/功耗 2×2；风扇/P-State/SM+显存时钟/PCIe 链路；高级 details：显存控制器%/功耗上限+占比/PCIe 最大能力/BusID/UUID/Compute/Persistence/运行状态/性能限制；ECC 8 行+retired/remapped） | GET /api/gpu/status（server.py:1571-1581 → _gpu_status_payload server.py:1479-1569；高级字段 :1528-1544） | GpuCollector.poll_once（gpu_collector.py:616）：nvidia-smi 20 列 CSV（NVSMI_QUERY :59-62，解析 :286-298）+ ECC 慢健康 60s（-q -d ECC :377）+ compute-apps 进程（:92 注：580 无 type 字段）+ throttle 位掩码解码（:261） | gpu_samples（db.py:190-208 + v6 高级列 :389-398：memory_controller_percent/power_limit_w/pcie_gen_max/pcie_width_max/performance_state/ecc_*） | app.js _buildGpuCard :1252-1414、applyGpuStatus :1426-1501 | ✅ |
| G2 | 限流原因（throttle reasons 标签） | /api/gpu/status throttle_reasons（server.py:1542-1544） | gpu_collector.py:108 位表、:261 解码 | 无（live） | app.js GPU_THROTTLE_MAP :1203-1214、gpuThrottleInfo :1215-1227 | ✅ |
| G3 | 数据过期徽标（stale > 3×poll_interval） | /api/gpu/status stale_seconds（server.py:1548-1554） | gpu.last_update | 无 | app.js applyGpuStatus :1464-1474 | ✅ |
| G4 | 驱动版本 + GPU 数量 | /api/gpu/status（server.py:1535 driver_version；detected） | nvidia-smi | 无 | app.js :1477-1493（index.html:1327-1328 gpuGpuCount/gpuDriverVer） | ✅ |
| G5 | 历史趋势 5 图（util/power/temp/fan/clock；range 15m-24h app.js:3589-3600） | GET /api/gpu/live?minutes&max_points（server.py:1583-1620；按 UUID 分组 + _downsample；memory_usage_percent 降采样后计算 :1609-1613） | gpu_samples | gpu_samples 全列 | app.js refreshGpuLive :3456-3463（≥1440min→mp=1000 否则 2000）→ charts.renderGpuUtilChart/PowerChart/TempChart/FanChart/ClockChart（charts.js:907/948/1004/1044/1074） | ✅（无 summary，与系统页不对称，见 D16） |
| G6 | 多卡切换（pick chips；未监控卡置灰默认隐藏） | /api/gpu/status detected + gpu_uuids_monitored（server.py:1562-1566） | device_uuids 过滤（gpu_collector.py:610-611；status 过滤 server.py:1507-1510） | gpu_samples（未监控卡停写新样本，历史保留） | app.js renderGpuPick :1705-1759（sig-diff 防抖 :1708-1711；未监控置灰 :1724-1727）→ redrawGpuCharts :1761-1768（gpuVisible 过滤） | ✅ |
| G7 | GPU 进程列表（>20 折叠 + 显示全部） | /api/gpu/status processes（server.py:1546-1547） | nvidia-smi compute-apps | 无 | app.js renderGpuProcesses :1519-1633（GPU_PROC_LIMIT=20 :1512；state.gpuProcShowAll :46；WDDM used_memory None→--） | ✅ |
| G8 | GPU 每日能耗（今日，梯形积分，按卡） | GET /api/gpu/daily?days=1（server.py:1622-1653；power_available 守卫 :1648-1652 防 0Wh 假象） | gpu_daily.energy_wh 梯形积分（_note_energy_gap gpu_collector.py:574-579；gap>3×poll=unknown 不积分；午夜分割） | gpu_daily（db.py:210-229：PK date+uuid；util/mem/temp/power sum/count/max + energy_wh） | app.js refreshGpuDaily :3465-3468 → renderGpuEnergy :1778-1837（!power_available→"不可估算" :1793-1807；无数据→空态 :1823-1834） | ✅ 但仅"今日"单行——无多日能耗趋势图（数据已在库，见建议 R3） |
| G9 | 无 GPU/禁用空态 | /api/gpu/status reason（server.py:1481-1500、:1555-1558） | — | — | app.js applyGpuStatus：#gpuUnavailReason :1431-1440；无 GPU 空态 :1443-1461 | ✅ |
| G10 | Settings 页 GPU 监控勾选（device_uuids） | PUT /api/config（server.py:1360-1396） | gpu.device_uuids | 影响后续 gpu_samples 写入 | settings.js readGpuUuids :105、renderGpuDetected :632-637、setGpuEnabled/Poll/Retention :158-160 | ⚠️ 需重启（见 §4） |

## 2. 数据流图（文字版）

**系统链路（psutil）**：psutil（CPU/内存/磁盘/网络，阻塞段 _sample_psutil system_collector.py:414，to_thread 执行 REL-1111-001 server.py:909-911）→ SystemCollector.poll_once_async（system_collector.py:452）→ live_ring（maxlen=150，:233；LIVE_RING_MAX :43）→ 每 history_interval_seconds 落库（:643-646，warmup 轮不写）→ DB system_samples（db.py:294-310）+ system_daily 增量 upsert（save_system_sample db.py:2127-2219，含保留清理 DELETE :2189）。驱动：server.py _system_periodic（server.py:892-915，仅 system.enabled 时创建 :891）。

**LHM bridge 链路**：native/hardware_bridge/HardwareSensorBridge.exe（C# Helper；scripts/build_bridge.py 构建：下载 NuGet LibreHardwareMonitorLib 0.9.2 :28-31/:51-65 → 拷 DLL :104-112 → csc 引用编译 :117-121；严格只读 Read() 不 Set，GPU Provider 在 bridge 侧禁用 docs/METRICS_DEFINITIONS.md:139-140）→ stdout JSON 行流 → hardware_sensor_provider._supervise_loop（hardware_sensor_provider.py:221-252；崩溃退避 2/4/8/16/30s :51；挂死看门狗 3×周期 kill 重启 docs:147）→ snapshot()（state 判定 :437-452、:474-475；30s 新鲜度 _SENSOR_STALE_SECONDS :57）→ 两路消费：① /api/system/sensors 直接读 snapshot（server.py:1966）；② server.py:901-908 注入 SystemCollector.set_advanced_sensor_values → CPU 封装功耗进梯形积分（advanced_cpu_power_w → _cpu_energy_delta system_collector.py:369-383）。传感器**不落库**。bridge 查找：hardware_sensor_provider.py:62-90（exe+同目录 DLL，缺失→None→unavailable，应用正常启动 :65）。

**GPU 功耗注入链**：GpuCollector.latest（power_draw_w）→ server.py:897-899 求和 → system.set_gpu_power_total（system_collector.py:344-346）→ /api/system/status power.gpu_total_w + monitored_components_w（server.py:1779-1781、:1820-1822）。GPU 无数据→None（不假 0）。

**GPU 链路（nvidia-smi，非 pynvml）**：nvidia-smi.exe 子进程（固定 NVSMI_QUERY 20 列 gpu_collector.py:59-62；CREATE_NO_WINDOW :57；超时 kill :125；cancel 时 kill 防孤儿 AUDIT-WIN-001 :913-914）→ 每 poll_once（gpu_collector.py:616）调用+解析（:286-298；列数不符行跳过 :62）→ device_uuids 过滤（:610-611）→ 能量梯形积分（gap>3×poll_interval=unknown :574-579）+ 午夜分割 → db.save_gpu_samples（db.py:1939-2010）：**每轮都写** gpu_samples + gpu_daily upsert + 保留 DELETE（:2005）。另有 60s 慢健康（ECC :377、静态字段 gpu_static：PCI BusID/Compute/Persistence server.py:1539-1541）与 compute-apps 进程（:92）。驱动：server.py _gpu_periodic（server.py:938-948，仅 gpu.enabled 创建 :937）；启动即 poll 一次（server.py:867-868）。

## 3. 轮询/刷新行为

**前端中央调度器**（static/js/polling.js，204 行）：LM.poll.register(name, {intervalMs, visibleIntervalMs, visibleOnly, run})（polling.js:32-48；最小 1000ms 下限 :36；同名去重 :33）；tick 按完成后的可见性重排（:84-109，in-flight 守卫 :86）；应用可见性 = document.visibilityState!=="hidden" AND window.__appVisible（pywebview 桥）（:23-30）；回前台 refreshAllNow 全量刷新（:112-130）。连续失败 streak：第 5 次才切"离线/不可用"态（polling.js:174-186；GPU 侧 app.js refreshGpuStatus :3433-3454 同语义）。

**注册表**（static/js/app.js；R = ui.refresh_interval_seconds×1000，默认 2s，app.js:3834）：
- gpuStatus：R/R，visibleOnly，全局（app.js:3838）
- sysStatus：R/R，visibleOnly，system+overview 页（app.js:3972-3984）
- sysLive / sysNetIface / sysInventory：固定 2000/2000，仅 system 页（app.js:3985-3991 / :3993-3999 / :4010-4016）
- sysSensors：2000/2000，system 页或 Settings 系统节（app.js:4000-4009）
- gpuLive / gpuDaily：2000/2000，仅 gpu 页（app.js:3963-3966 / :3967-3970）
- 页面入口：system → LM.system.init() + 6 路首刷（system.js:767-775）；gpu → refreshGpuStatus+Live+Daily（app.js:3814-3817）
- range 段：系统 15/60/360/1440（system.js:743-751）；GPU 同（app.js:3589-3600）。max_points：系统 _rangePoints :181-186；GPU :3456-3463

**采集侧**：system：poll_interval_seconds（默认 2.0，config.py:577-580 校验 1-3600）驱动循环；history_interval_seconds（默认 2.0，:581-584）控制落库节流（system_collector.py:643-646）——**分离存在但默认同值**；首轮采样延迟一个 interval（server.py:894 先 sleep）。GPU：poll_interval_seconds（默认 2.0）驱动；**无 history_interval 分离**——每轮 poll_once 都写库（含保留 DELETE db.py:2005）。sensors：advanced_sensor_interval_seconds（默认 2.0，config.py:591-595）在 bridge Popen 时传 --interval，之后不可变。

## 4. 配置键影响（全部需重启）

PUT /api/config（server.py:1360-1396）：validate_updates 校验 → 原子写配置文件 → 返回 restart_required =（变更键 ≠ ui.theme）（:1392）；docstring :1369 明示"除 ui.theme 外都需重启"。内存 config 对象**不回读**，循环读冻结属性 → 所有 system.*/gpu.* 键实际重启生效。settings.js 保存 toast 提示重启（settings.js:422-440，:437）。

| 键 | 校验/默认（config.py） | 生效方式 |
|---|---|---|
| system.enabled | bool，默认 true | 仅启动时检查一次（server.py:891 决定 _system_periodic 创建）→ 重启 |
| system.poll_interval_seconds | float 1-3600，默认 2.0（:577-580） | 循环每轮读属性（server.py:894）但对象冻结 → 重启 |
| system.history_interval_seconds | float 1-3600，默认 2.0（:581-584） | 落库节流读 self.config（system_collector.py:646）→ 重启 |
| system.history_retention_hours | 1-8760，默认 48（:585-588） | save_system_sample 传入（db.py:2145）→ 重启 |
| system.advanced_sensors | bool，默认 true（:589-590） | Provider 构造时读取（hardware_sensor_provider.py:118：AND Windows）→ 重启 |
| system.advanced_sensor_interval_seconds | 1-3600，默认 2.0（:591-595） | bridge Popen --interval 一次 → 重启 |
| gpu.enabled | bool（:488-498 节） | 启动任务创建（server.py:937）+ _gpu_status_payload 实时读（:1491）但对象冻结 → 重启 |
| gpu.poll_interval_seconds | 1-3600，默认 2.0 | 循环读（server.py:941）→ 重启 |
| gpu.history_retention_hours | 默认 48 | save_gpu_samples（db.py:1951）→ 重启 |
| gpu.device_uuids | list | poll 过滤（gpu_collector.py:610-611）+ status 过滤（server.py:1507-1510）+ 前端 chips（app.js:1724-1727）→ 重启 |

**gpu.enabled=false 重启后预期**：无 _gpu_periodic；/api/gpu/status 返回 reason "gpu monitoring disabled"（server.py:1491-1500，detected 仍暴露）；前端空态 + #gpuUnavailReason（app.js:1431-1461）；gpu_samples 历史保留，/api/gpu/live 仍返回旧历史。
**gpu.device_uuids 改动重启后预期**：poll 只写选中卡（:610-11）；status gpus 过滤掉未选卡（server.py:1503-1510 注释：防"陈旧最新采样"误导）；detected 全量供 Settings 勾选；/api/gpu/live **不过滤**（server.py:1598 取全部行）→ 未监控卡旧历史仍进图表，但前端 chips 置灰且默认隐藏（app.js:1724-1727）；取消监控的卡历史永久保留 gpu_samples。

## 5. 缺陷/缺口清单（证据明确）

1. 🧊 **死代码 SystemCollector.run()**（system_collector.py:692-709）与 **GpuCollector.run()**（gpu_collector.py:883-889，docstring "常驻循环：每 poll_interval_seconds 一轮，自身永不退出"）——全仓库无生产调用点（server.py 用自建 _system_periodic/_gpu_periodic）。误导性 API 表面。
2. 🧊 **死分支 + 文档矛盾（网络接口选择器）**：system.js _renderNetIface :274-276 的 `netIface === "sum"` 分支永不可达——_buildNetIfaceSelect :224-245 只生成"自动"+各接口，无"接口合计"选项；而 server.py:1868 docstring 声称"选'接口合计' = 全 NIC 求和（当前历史口径）"。三处口径互相矛盾。
3. ⚠️ **系统采集无首轮即时采样**：_system_periodic 先 sleep 后采（server.py:894）→ 启动后第一个 poll_interval 内 /api/system/status 全 null（latest=None 路径 server.py:1773-1776）；GPU 有启动即 poll（server.py:867-868）——不对称。
4. ⚠️ **GPU 落库无节流（写放大）**：gpu_samples 每 2s 一轮全写 + 每轮附带保留 DELETE（db.py:2005）；system 侧有 history_interval 分离（system_collector.py:643-646）。GPU 缺同等机制；且两表的 DELETE 都在每次 save 内执行（db.py:2005、:2189）。
5. 📄 **过期注释"默认 5s"**：db.py:288（"system_samples：默认 5s 一条"）；gpu_collector.py:22、:478（"每 5 秒"/"每 5 秒刷屏"）——实际默认 2s（config.py:577-584、gpu 节）。
6. ⚠️ **bridge 缺失降级偏静默**：_find_bridge 找不到 exe/DLL → None → state unavailable（hardware_sensor_provider.py:62-90、:227-231 仅记一次 WARNING 事件，_bridge_missing_logged）；应用正常启动（:18-19、:65）。**级联后果**：CPU 温度/封装功耗=None→UI "--"；CPU 能耗积分停用（advanced_cpu_power_w None → _cpu_energy_delta 返回 {}，system_collector.py:369-372）→ system_daily.cpu_energy_wh 恒空、组件合计只剩 GPU（server.py:1779-1781）；系统页仅徽标"硬件传感器不可用"（system.js:296-298），**不提示"CPU 能耗因此缺失"的因果**。
7. 🧊 **no-op 分支**：hardware_sensor_provider.py:438-439 `if state != "unavailable" or force: pass`——条件体为空的死逻辑。
8. ⚠️ **传感器计数口径错误**：GPU 传感器计入 "storage" 类（hardware_sensor_provider.py:430-431）→ Settings 分类计数误导（docs/METRICS_DEFINITIONS.md:139-140 说 bridge 侧 GPU 已禁用，但 provider 侧计数仍归类存储）。
9. 📄 **API.md 缺条目**：/api/system/network-interfaces（server.py:1862）未列入 docs/API.md:70-74；/api/system/live 描述为"最近 N 小时"而参数是 minutes（:1833，1~1440）。
10. ⚠️ **per-NIC 网络历史不落库**：system_samples.network_rx/tx_bps 单值列（默认接口速率，识别失败回退全 NIC 合计，system_collector.py:519-557）；network_interface 字段 live-only（:176 注释）→ 接口选择器切 NIC 后**历史图不会变**（图表读 DB），live 卡才会变——用户预期落差；且合计/单接口口径随默认接口识别状态静默切换。
11. ⚠️ **per-core 热力图 live-only**：无 DB 列，ring 150 点 ≈ 5min（2s 轮）；切页/刷新即丢。
12. 📄 **wall_power_w 恒 null**（server.py:1823、:1767 docstring）：UI 显示"未配置"（system.js:135，index.html:1260 静态文案）；数据模型预留但**无配置键**可填——半实现。
13. ⚠️ **/api/gpu/live 无 summary**：系统页 live 有 _system_live_summary（server.py:230、:1860），GPU 无对应物——图表头分析摘要能力不对等。
14. ⚠️ **GPU 页无多日能耗趋势**：gpu_daily 已存全部历史（db.py:210-229，API 支持 days≤365 server.py:1623）但前端只取 days=1 渲染"今日"单行（app.js:3465-3468）；系统页同样只用 days=1（system.js:203-212）而 /api/system/daily 支持 30 天。数据在、图缺。
15. ⚠️ **Uptime 依赖 CIM**：sysUptime 由前端用 inventory.boot_time 计算（system.js:155-157）——inventory 是启动时 CIM 读一次（server.py:870-874），CIM 失败/未刷新则恒 "--"，与服务真实 uptime 脱节。
16. ⚠️ **settings.js `|| 2` 回退**（:159-160、:183-187）：配置值合法时正常，但把 0/缺失静默当 2 显示（校验下限本为 1，影响小）。
17. ✅ **无 GPU 机器页面表现（验证为正常）**：/api/gpu/status available=false+reason（server.py:1555-1558）→ 空态"无 GPU"+原因行（app.js:1431-1461）；GPU 能耗区空态"无能耗数据"（app.js:1823-1834）；系统页组件功耗=仅 CPU（server.py:1779-1781）；gpuStatus 轮询继续但无害。
18. ⚠️ **nvidia-smi 580 compute-apps 无 type 字段**（gpu_collector.py:92 注释）——进程列表类型列为"--"（WDDM used_memory 同理，server.py:1546）。

测试覆盖清单：tests/test_system_collector.py、tests/test_system_api.py、tests/test_gpu_parser.py、tests/test_gpu_collector.py、tests/test_gpu_api.py。

## 6. v1.5.0 改进建议（正确性 > 功能完整性 > 实时性 > 性能）

**正确性**
1. 删除或改造两个死 run()（system_collector.py:692-709、gpu_collector.py:883-889）：要么 server 改用它们（消除双份循环逻辑），要么删除。
2. 修复网络接口选择器三处矛盾（D2）：补"接口合计"选项或删 sum 分支 + 改 server.py:1868 docstring；统一"历史=默认接口/合计"口径并在 UI 标注。
3. 修正过期注释（D5：db.py:288、gpu_collector.py:22/478 的 5s→2s）。
4. 补 API.md 缺失条目（D9）+ /api/gpu/live 加 summary（D13，对齐 _system_live_summary）。
5. 清理 no-op 分支（hardware_sensor_provider.py:438-439）；修正 GPU 传感器计数归类（D8）。
6. 系统采集启动即采一次（对齐 GPU server.py:867-868，消除 D3 空窗）。
7. bridge 缺失时把因果显性化（D6）：/api/system/sensors 返回 reason，系统页在能耗区标注"CPU 能耗不可用：硬件传感器桥缺失"。

**功能完整性**
8. **配置热生效**（v1.5.0 核心目标）：PUT /api/config 后重载内存 config 并通知订阅者。低成本路径：system/gpu 循环已每轮读属性（server.py:894/941、system_collector.py:646）——只需 PUT 时就地更新 cfg 对象；enabled/advanced_sensors/bridge interval 需任务启停或 bridge 重启（可先支持间隔类热更、开关类仍重启，UI 分态提示）。
9. 补 GPU 多日能耗趋势图 + 系统每日能耗趋势图（D14）：gpu_daily/system_daily 数据与 days≤365 API 已就绪，纯前端+图工作。
10. per-NIC 网络历史落库（D10）：system_samples 加 interface 维度列或独立表，使接口选择器可切历史。
11. wall_power 提供配置键（外部功率计占位落地）或移除"未配置"静态文案（D12）。
12. per-core 热力图可选持久化/明确标注"仅当前"（D11）。

**实时性**
13. SSE/WebSocket 推送通道（v1.5.0"实时数据刷新架构"）：系统+GPU 状态/图表增量走单通道，替代 8 路 2s 轮询；服务端已有可见性/streak 基础设施可复用；GPU 侧本就只能 2s（nvidia-smi 成本），推送可消除前端空转请求。
14. 轮询参数统一挂到 ui.refresh_interval_seconds（当前 sysLive/sysSensors 等硬编码 2000ms，app.js:3985-4016）。
15. GPU 引入 history_interval 分离（对齐系统侧）：live 图走 ring/内存，DB 按 history_interval 写。

**性能**
16. 保留清理节流：DELETE FROM gpu_samples/system_samples 不必每 2s save 都跑（db.py:2005、:2189）——改为每 N 次或每 X 分钟一次。
17. 24h 图已后端降采样（_downsample server.py:191）；可进一步对 >6h 窗口预聚合（分钟桶）减少传输。
18. nvidia-smi 每 2s 一子进程（≈1800 次/h）：进程列表/ECC 已分离慢周期（60s），主查询保持；如需再降频可自适应（页面不可见时放宽 GPU 循环——当前 _gpu_periodic 不感知前端可见性）。
