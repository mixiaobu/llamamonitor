# TokenMonitor 1.5.0 回归检查

基于 mixiaobu/llamamonitor 的 458b49f。把本压缩包的 checks 目录放到仓库根目录。在有原项目依赖的环境运行下列命令。

```powershell
python checks/check_backend.py
node checks/check_frontend.cjs
```

Python 脚本依赖仓库原有模块和测试工具，使用临时 SQLite、临时配置、回环模拟服务与进程内 FastAPI。建议 Python 3.12。非 Windows 平台只适配导入，不模拟注册表或桌面操作。Node 脚本使用内置模块和模拟控件，建议 Node 18 以上。没有向真实推理服务发送请求。不要把脚本放进正式安装包。

## UI 巡检（统一入口：scripts/ui_audit.py）

UI 巡检不在 checks/ 下重复造脚本——统一入口是仓库既有的 scripts/ui_audit.py（基于 Microsoft Edge CDP，只读连接被测实例；150% 缩放变体为 scripts/ui_audit_150.py）：

```powershell
.venv-final\Scripts\python.exe scripts\ui_audit.py check    # 自动检查矩阵（溢出/控件/网络/轮询/活动页校验）
.venv-final\Scripts\python.exe scripts\ui_audit.py smoke    # 冒烟：启动 Edge、打开、截图、基础检查
```

需要 websocket-client（.venv-final 已捆绑）与本机 Microsoft Edge。运行前先用临时配置启动被测应用（--url 指定，默认 http://127.0.0.1:8790；工具使用独立临时 profile，不碰正式数据库）。完整子命令（baseline/check/interact/stress/version）与选项见脚本头部 docstring。

## 基线结果

在 1.5.0 上，这两条命令应以非零退出码结束。它们是按期望行为编写的回归测试。失败是检测到相应偏差的信号，不能按失败行数推算独立缺陷数。

- 后端 7 个方法。非法配置拒绝测试通过。其余 6 个方法中包含 15 个失败断言或子测试，覆盖跨日缺口、切换服务、llama.cpp 分析接口、档案编辑、切回旧配置、Strata 写入调度。热修改检查先读调度间隔，间隔通过后再确认真实运行次数。
- 前端 8 项。采样间隔的编辑标记对照通过。另 4 个设置项、手动分页、反向日期和基线选择均未通过。脚本只验证当前 JavaScript 处理逻辑。若改成事件委托、游标分页或前端按组比较，应同步更新适配器，在实际浏览器中保留同等结果断言。
- 独立抽取仓库已有的 40 个测试模块运行，803 项通过 801 项。两项未通过分别为 test_lock_longer_than_busy_timeout_then_retry_succeeds 和 test_info_model_path_filename_only_for_remote。前者初始化 SQLite schema 时被写锁阻塞，后者涉及 Linux 对 Windows 路径分隔符的处理。此结果来自 Linux，不能代替完整 Windows 测试。

压缩包中的两份日志是基线执行结果，已隐去工作区绝对路径。运行时长和时间戳会变化。修复后请复跑，按每个行为判断。

## 补充人工验收

使用临时副本，单改每个设置后检查保存状态、网络请求和回读。配置 A、B 切换时同时核对档案列表、时间线、请求明细、统计、CSV 和报告。另用一组已知数据验证基线 B 的样本数和均值与同窗全量不同。手动翻到第四页要在自动刷新触发前查看一次，再等刷新后核对一次。保留截图和网络证据，避免记录密钥或用户请求正文。
