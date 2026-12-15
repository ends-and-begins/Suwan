# 苏晚 v7 候选版 —— 恢复验收与本地交付

> 审查补修（2026-11-22）：954 项测试及六项离线检查通过，修复状态轮询误锁记忆、设置覆盖外部更新、关系计算重复整库校验、文档任务失败退出会话四项问题。修改前的完整备份已校验。详见 [本轮补修记录](docs/review-fixes-20261107.md)。

> 本地补修（2026-10-21）：878 项测试及六项离线门禁通过，修复边界审查确认的 8 类可靠性问题，包括 API 异常回复、取消卡顿、非法 Unicode、环境回滚、队列关闭与故事预览。修复内容和 API 操作见 [本轮补修记录](docs/reliability-fixes-20261021.md)。

> 本地更新（2026-10-20）：暖色 UI 与 API 免新增安装后备。双击 `start_gui.bat`；DeepSeek 当前使用 `deepseek-flash`。启动步骤、真实连通测试和验证边界见 [API 免安装说明](docs/api-no-install.md)。无需为这一步运行 `pip install -e .`。

> 状态：2026-10-20，第七版最终测试前的5项审查问题已补修。803项测试、六项离线门禁及10项冻结交付任务全部通过，无跳过；新增9项回归，原测试方法保留。观测现在检查核心与真实时钟推进，通知/设置故障会失败；启动、解包和实际实例锁恢复验收已补强。原24小时观测已中断，尚未完成，7天人工使用为PENDING。详见 [第七版补修报告](docs/round7-fix-report.md)、[第七版执行记录](docs/round7-report.md)、[候选包使用说明](docs/release-user-guide.md)及 [第七版设计](docs/round7-design.md)。第七版对应原计划阶段6，仍是候选版，包内项目版本为0.1.0；当前依赖环境验证不代表全新Windows安装通过。真实接口、声卡、人工易用性，以及第五版真实模型8/10正确、至少5组有效改善仍待实测。固定记忆检索仍为 Top-3 20/20、Top-1 14/20。
> 本项目承接旧版模块拆分代码，采用 **asyncio 事件总线 + 器官(organ) 架构**。
> 桌面操作与设计见 [第六版桌面说明](docs/desktop-v6.md)、[第六版补修报告](docs/round6-fix-report.md)及 [第六版设计](docs/round6-design.md)。学习基础见 [第五版补修报告](docs/round5-fix-report.md)、[第五版验收报告](docs/round5-report.md)、[学习使用说明](docs/learning-v5.md)和 [第五版设计](docs/round5-design.md)。第四版基础见 [严格审查补修报告](docs/round4-fix-report.md)、[第四版验收报告](docs/round4-report.md)及 [活动、预算与恢复说明](docs/activities-v4.md)。人格与记忆沿用 [人格与交流说明](docs/personality-v3.md)、[记忆使用与升级说明](docs/memory-v2.md)。历史验证见 [第三版补修报告](docs/round3-fix-report.md)、[第三版报告](docs/round3-report.md)、[第二版补修报告](docs/round2-fix-report.md)、[第二版验收报告](docs/round2-report.md)、[第一版严格审查修复报告](docs/review-fix-report.md)和 [第一轮验收报告](docs/round1-report.md)，后续目标见 [阶段性迭代计划](docs/iteration-plan.md)。

## 历史重构路线（详见 docs/milestones.md；下列勾选为历史记录）
- M0 规划/基线盘点 ✅
- M1 工程骨架（包结构/配置/总线/事件模型）✅
- M2 核心器官（节律/情感/记忆/反思/目标/自主）✅
- M3 认知服务（对话/独白/自主行为）✅
- M4 适配器与持久化（LLM/TTS/浏览器/存储/迁移器/reflection/share/doc）✅
- M5 前端（REPL、tkinter 界面与桥接代码已具备）✅
- M6 验收：历史记录为主体完成、人工验收待完成；当前本地可靠性复验见第一轮验收报告

## 运行
```powershell
# 离线门禁：临时源码副本；禁用 dotenv/真实网络；编译、测试、静态守卫、冒烟、对照、自检
python scripts/run_tests.py --timeout-seconds 600

# 机器较慢或完整套件需要更长时限时（不改变单项断言与超时）
python scripts/run_tests.py --timeout-seconds 1200

# 行为对照（本地兜底类别断言 6/6）
python scripts/parity.py

# 集成演练：10次重启、备份恢复、真实 REPL 进程和 Tk 控件（需可用桌面与 tkinter）
python scripts/acceptance_round1.py --output acceptance-result.json

# 审查修复集成演练：另覆盖真实同步工作线程退出、GUI自动播放和停止（假SDK/播放器）
python scripts/acceptance_review_fixes.py --output review-fix-result.json

# 第二版固定30场景（检索与存储），以及实际记忆页/REPL演练
python scripts/acceptance_round2_retrieval.py --output memory-result.json
python scripts/acceptance_round2_ui.py --output memory-ui-result.json

# 第三版冻结20个互动约束场景（本地运行时与假模型提示词）
python scripts/acceptance_round3.py --output interaction-result.json

# 第四版：24小时虚拟时钟模拟、请求中进程强退与重启记账（假SDK）
python scripts/acceptance_round4.py --output activity-result.json

# 第五版：10组冻结资料任务，受控规则计算器验证学习流程（不测真实模型效果）
python scripts/acceptance_round5.py --output learning-result.json

# 第六版：8项冻结桌面任务，真实Tk控件、临时数据、假SDK
python scripts/acceptance_round6.py --output desktop-result.json

# 第七版：10项冻结交付任务；需提供已校验旧版src以验收升级/回退，缺失失败
python scripts/acceptance_round7.py --legacy-source "<第六版源码备份的src目录>" --output delivery-result.json

# 构建白名单源码候选包（目标文件必须不存在，父目录须已存在）
python scripts/release_round7.py --output "<新候选ZIP路径>"

# 交互 REPL（含 /tts <话> /voice <名> /api /net /doc /status /cfg）
$env:PYTHONPATH="src"; python -m suwan.frontends.repl --home <数据目录>

# 一问一答（冒烟）
python -m suwan.frontends.repl --smoke "你是谁？" --home <数据目录>

# 可选开发依赖（ruff/mypy/pytest 等；当前门禁未执行 ruff/mypy，测试数为 run_tests 实时输出为准）
# 也可直接双击根目录一键启动：start_repl.bat（对话）/ start_gui.bat（图形界面）
pip install -e ".[dev]"
```
> 保留旧版 `<home>/data` 到 `<home>/v2` 的导入入口，不修改旧文件；迁移前请备份。
> 迁移先严格校验，再持锁提交；目标落盘后写版本化标记，失败重试有收据去重。无旧源时不写标记。
> 旧版/无效标记会显示恢复警告并保留原件，不自动重新导入；恢复方法见严格审查修复报告。
> 数据默认根为 `D:/SuwanData`（`SUWAN_HOME` 可覆盖）。
> 浏览器白名单：默认内置清单；可用 `SUWAN_BROWSER_CONFIG=<json>` 覆盖。显式空列表拒绝全部，显式配置读错/格式错会拒绝启动。
> EventBus 持久化/重放为保留能力，默认不启用（重放会对副作用订阅者重复分发）。
> `.env` **权威来源=项目根 `.env`**（不受启动目录影响）；可用 `SUWAN_ENV_FILE=<路径>` 显式指定。
> 离线工具自动设置 `SUWAN_SKIP_DOTENV=1`；程序构造隔离配置可使用 `Settings.from_env(env={}, load_env=False, home_dir=...)`。
> 同一 `<home>/v2` 目录只允许一个运行实例。关键数据损坏时拒绝启动并保留原件；恢复步骤见验收报告。
> 分享文件确认记忆落盘后移入 `<home>/share/.processed/`，失败保留原件。第一轮已暂停破坏性记忆压缩。
> GUI“记忆”页或 REPL `/memory help` 可查看、搜索、设置、纠正、遗忘及暂停。旧列表首次升级前保留原字节副本；旧代码不能直接读取新版记忆文件。
> 状态页可查看与控制活动；REPL 支持 `/activities`、`/pause`、`/resume`、`/continue ID`、`/discard ID`。外部调用默认每日40次，文本输出累计预留32768；主动展示每日最多8条、22点至次日8点安静。预留不等于实际token或费用，详细配置和回退规则见第四版使用说明。
> 学习入口：状态页“查看学习”，或聊天框/REPL `/learn help`。先准备资料记忆ID与任务JSON，再用 `/learn load` 登记、`step` 或 `run` 执行。每项首次完整任务最多四个模型阶段，共用调用预算；本轮不自动在后台学习。原资料更正或遗忘会撤销关联学习内容和当前目标证据，具体见学习使用说明。
> 桌面入口：对话页“今日回顾”搜索经历、活动与学习来源；设置页可滚动并保存模型、安静时段、主动上限、预算与音量，显示数据位置并导出当前逻辑快照。REPL使用 `/desk today`、`/desk find 关键词`、`/desk settings`、`/desk set volume 60`、`/desk export`。近期对话只属于本次会话，逻辑导出不能代替完整恢复备份。
> `docs/reference/` 只保留盘点清单（`suwan23-inventory.md`/`suwan-mvp-inventory.md`）；
> 历史源码可在当前工作区上级目录的 `suwan project`、`suwan_project 模块拆分`、`suwan_mvp` 查阅。

## 模型供应商配置
在项目根 `.env`（已 gitignore）填写密钥；`Settings.from_env()` 顶层自动加载。
供应商全部走 **OpenAI 兼容协议**；密钥留空=不可用（自动本地兜底）。
默认模型可用 `MODEL_<供应商大写>` 覆盖（如 `MODEL_OPENAI=gpt-4o`）。

| 供应商 | env 变量 | 默认模型 | base_url（默认） |
|---|---|---|---|
| deepseek | `DEEPSEEK_API_KEY` | deepseek-flash | https://api.deepseek.com |
| openai (ChatGPT) | `OPENAI_API_KEY` | gpt-4o-mini | https://api.openai.com/v1 |
| gemini | `GEMINI_API_KEY` | gemini-2.0-flash | https://generativelanguage.googleapis.com/v1beta/openai/ |
| qwen | `DASHSRCOPE_API_KEY` | qwen-turbo | https://dashscope.aliyuncs.com/compatible-mode/v1 |
| moonshot (Kimi) | `MOONSHOT_API_KEY` | kimi-k2-0711-preview | https://api.moonshot.cn/v1 |
| glm (智谱) | `ZHIPU_API_KEY` | glm-4-flash | https://open.bigmodel.cn/api/paas/v4/ |
| mimo（小米 MiMo） | `MIMO_API_KEY` | mimo-v2.6-pro | https://api.xiaomimimo.com/v1 |
| minimax（MiniMax） | `MINIMAX_API_KEY` + 明确确认 | MiniMax-M2.7 | https://api.minimax.cn/v1 |
| ollama（本地, 免密钥） | — | llama3.1 | http://127.0.0.1:11434/v1 |

切换供应商：REPL `/model <供应商标识>`（`/cfg` 看当前）；GUI“设置”页选择供应商和具体模型。
TTS 独立使用小米 MiMo 通用 API 的 `MIMO_API_KEY`，生成 WAV；GUI 支持播放和停止。
旧版 `MINIMAX_API_KEY` 有平台归属歧义，默认暂停调用；确认它属于 MiniMax 后另设 `SUWAN_MINIMAX_KEY_CONFIRMED=1`。MiMo Token Plan 凭据不能混用。详见 [供应商配置与历史迁移](docs/provider-configuration.md)。

## 桌面报告节点

资料报告默认为本机执行。需要由已配对设备核验资料并领取报告副本时，参阅[桌面报告节点说明](docs/v2-g3-desktop-report-nodes.md)。

## 基准决策
| 项 | 决定 |
|---|---|
| 改造基准 | 当前工作区代码（功能最新） |
| 目标架构 | B：事件总线 + 器官（asyncio，参照 suwan_mvp 升级） |
| 约束 | 开放（允许新依赖；数据格式可迁移；前端可 headless/CLI 优先） |
| 交付 | 另建目录开发，验证通过后替换 |
