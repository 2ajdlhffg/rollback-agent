# 回滚派 Agent（双门验收 + 触发式扩候选）

## 评审地图（30 分钟跑通对账）

| 时间 | 做什么 | 看什么 |
|---|---|---|
| 0–2 分钟 | `./install.sh` | Python≥3.10、零第三方依赖、版本 0.1.0 |
| 2–5 分钟 | `./run.sh` | 单测→mock 冒烟→隐藏验收 7/7→失败样例 incomplete/退出码 4 |
| 5–10 分钟 | 读 `docs/技术报告骨架.md` 第 1 页 | 指标表速览（正式报告 = `docs/技术报告.md`，骨架只作速览；TBD 为待真实模型，未冒充结果） |
| 10–20 分钟 | 对账 `evidence/sample-run/` 与 `evidence/sample-failure/` | summary 双门/expand_decisions、ledger 八类事件、budget、真实 tests-after 日志 |
| 20–30 分钟 | `python3 eval/verify_evalset.py` + 读 `deploy/README.md` | 建集验收八题（开发集）、指定模型部署探针门禁 |

真实模型：指定模型公布后按 `deploy/start_model.sh` 部署（parser 写死必传），
再以 OpenAI 兼容端点跑统一 CLI（见下「真实模型」）。mock 只证明管道，不证明能力。

2026 秋季启元人工智能大赛 · 智能体赛道赛题一「仓库级自主功能开发智能体」。
纯 Python 标准库，零第三方依赖。差异点：证据绑定、编辑护栏与失败回滚、预算治理。

> 状态（2026-12-24）：触发式扩候选（N=3 不默认）、功能门+回归门双门、失败指纹止损/
> 观察遮蔽/预算改策略、冻结盲测 4 题已密封（未解封未计分，密封包不随公开包发布）、
> 开发集 8 题（冒烟 3+真实 PR 核心 5）建集验收全过、**全量单测 255/255（本地+服务器双绿）**、
> 消融四配置 2026-12-24 练兵真跑完成（A 隐藏 3/5、B 1/5、D 全 completed 但隐藏 1/5 假完成、C 同 A 多烧 7100 Token）。
> 练兵模型 Qwen3.8-27B 4-bit（RTX 5090，**非指定模型**）核心五题 triggered：
> 隐藏验收累计 **5/5（混合版本累计：real1=198 版、real2=240 版、real3=209 版、
> real4=198 版、real5=232 版，不是同版本全量）**、completed **3/5**（real1/2/3）；
> real4 hidden true 但回归门拦截（证据不足定性）、real5 hidden true 但回归失败 test_set_prop_invalid。
> 240 版同版本五题全量（2026-12-24 首次计分）：completed **2/5**、隐藏 **3/5**、85912 Token，
> 与混合累计并列不混报，不宣称五题全过。服务器单测 255/255（曾 238/240，垫片环境 bug 已修复复测双绿）。
> 组委会指定模型未公布，指定模型成绩 TBD；mock 数字只证明管道，不证明模型能力。

## 怎么跑

冒烟题（mock 模型，只证明管道通，不证明模型能力）：

```bash
# 在包根目录直接跑（agent 为可执行文件，无 agent/ 子目录）
./agent run --repo fixtures/toy_repo --task fixtures/toy_repo/TASK.md \
  --out /tmp/agent-smoke-out --model mock
# 隐藏验收在产出副本上独立判分（Agent 不可见）：
python3 fixtures/hidden/test_acceptance_truncate.py /tmp/agent-smoke-out/repo
```

真实模型（OpenAI 兼容端点，如 InfiniLM 推理服务）：

```bash
export AGENT_MODEL_ENDPOINT=http://127.0.0.1:8000
export AGENT_MODEL_NAME=<指定模型名>
# export AGENT_API_KEY=...   # 如需；只从环境变量读，不进日志
./agent run --repo <仓库路径> --task <任务说明文件> --out <输出目录> \
  [--max-tokens N] [--max-calls N] [--timeout 秒]
```

## 统一接口

- 必填：`--repo`、`--task`/`--task-text` 二选一、`--out`（已存在且非空则报错，不覆盖旧产物）。
- 退出码：0 完成 / 2 参数错 / 3 预算耗尽收尾 / 4 未完成正常收尾 / 5 环境错。
  除参数错外任何结局都在输出目录留完整产物。
- 输出目录：`summary.json`、`report.md`、`changes.patch`、`repo/`（修改后副本，
  原仓库不污染）、`ledger.jsonl`（八类事件只追加）、`budget.json`、
  `logs/tests-baseline.txt`、`logs/tests-after.txt`。

## 模块

| 模块 | 职责 |
|---|---|
| `cli.py` | 统一 CLI 与退出码 |
| `ledger.py` | EvidenceLedger：JSONL 八类事件、seq 连续、增量落盘 |
| `budget.py` | BudgetGovernor：token/调用/时间计量与上限、超限收尾 |
| `repomapper.py` | 文件树 + 符号粗索引（Python ast / 其他语言启发式）+ 测试入口探测 |
| `retriever.py` | 关键词定向检索（50 条限额）+ 100 行窗口读取 |
| `editor.py` | SEARCH/REPLACE 补丁 + 护栏（唯一匹配、语法检查、拒绝回滚、检查点） |
| `executor.py` | 命令执行（超时/截断/危险拦截）+ TestRunner 基线失败集 |
| `model.py` | ModelAdapter 三档解析（原生 tool_calls / JSON 指令 / 纯文本补丁）+ mock + OpenAI 兼容端点 |
| `planner.py` | 接口契约提取 + 子目标清单（模型规划留接口） |
| `pipeline.py` | 编排：地图→计划→基线→检索→候选(触发式扩)→双门评估→选优回滚重应用→收尾 |
| `gates.py` | 双门（功能验收证据+回归无新增失败）、触发式扩候选判定、选优与失败分类 |
| `repair.py` | RepairLoop：失败指纹止损、观察遮蔽保留收尾证据、预算策略（资源权重可调） |
| `export_sync.py` | 导出同步后处理：确定性补齐 `__init__` 导出（real1 过题关键修复，零模型调用） |
| `function_runner.py` | 函数式测试降级运行器：环境缺 pytest 时以标准库跑回归（real4 修复），证据不足不扩候选 |

## 部署与启动探针（deploy/，InfiniLM 路径未真部署）

指定模型未公布，InfiniLM 路径未真部署；练兵模型 Qwen3.8-27B 已于 2026-12-23
在 RTX 5090 上另路真部署真跑（transformers 自写 OpenAI 兼容 API，非 deploy/ 路径，
见 `docs/技术报告.md` §3.5）。

```bash
MODEL_PATH=/data/shared/models/<指定模型> ./deploy/start_model.sh --daemon
python3 deploy/probe.py --mock   # 离线：内置 mock 端点跑协议探针六样例
```

`start_model.sh` 把 `--tool-call-parser` 写死必传（默认 none 会拒绝 tools；
显式 `--parser` > 按模型路径推断 > deferred/推断不出直接报错），模型路径/端口
可配；启动后自动跑 `probe.py` 六样例（普通/单工具/多工具/流式切分/非法JSON/
未知工具），探针不过杀进程并打印自诊断（parser 未设/模型 deferred/schema 错/
预算截断各有明确报错与修复）。细节见 `deploy/README.md`。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

含编辑护栏拒绝回滚、账本序号、预算上限、三档解析、仓库地图、
mock 全闭环 + 隐藏验收判分、参数错退出码 2、预算耗尽退出码 3 且产物齐全。

## 双门与触发式候选（2026-12-23）

- 功能门：主契约符号（签名函数名）须在非测试文件定义且有新增/变更证据
  （基线差分，测试文件定义与空补丁不算），定义模块可导入且符号可达，
  签名关键字参数一致；无主契约/无证据时 sufficient=False 判未过。
- 回归门：基线与修改后都须真跑、有实际测试数>0、退出码与失败集一致
  （unittest/pytest 格式均解析），且无新增失败；任一侧证据不足判未过，
  不许空转假过。测试入口按布局探测（根 tests/、src/<pkg>/tests、pytest 标记仓）。
- 胜者重应用后真跑测试复核，`logs/tests-after.txt` 为真实输出，
  与候选评估不一致降级 incomplete。双门全过才 `completed`。
- mock 必须显式 `--model mock`；无端点配置报错退出码 5，不默认 mock。
  单次模型调用带 max_tokens=剩余预算、timeout 受剩余时间约束；
  未预期异常兜底 env_error（退出码 5）并留 summary。
- 扩候选触发条件：高风险任务 / 首候选双门未全过（信号不足）/ 无可用候选，
  且预算余量 ≥0.35、未达上限 3；判定与依据写入 summary `expand_decisions`
  与 ledger。候选逐个应用→双门评估→回滚，选优后重应用胜者，
  选择依据（双门/静态/改动范围/diff 行数）记录在案。重复候选停止扩。
- `--candidates off` 为单次生成强基线模式，与触发式同题对比。

## 自测集与计分口径

```bash
python3 eval/verify_evalset.py          # 建集验收四步
python3 eval/run_eval.py --model mock --out /tmp/eval1.json  # 强基线对比
```

- 冒烟层 3 题（truncate/parse_duration/backoff_delays），清单见
  `fixtures/eval/manifest.json`。来源为本地构造 PR 式回退题（完整实现回退为
  父状态），非外部真实 PR，保留作管道冒烟。
- 核心层 5 题为真实开源功能 PR 回退题（2026-12-23 联网核验，并列不替换冒烟）：
  real1 more-itertools#1166 `subfactorial`（MIT）、
  real2 boltons#388 `human_readable_list`（BSD-3-Clause）、
  real3 croniter#202 `precision_in_seconds`（MIT，依赖 python-dateutil）、
  real4 parse#230（MIT）、real5 addict#130 freeze/unfreeze（MIT）。
  父提交裁剪快照+PR 描述改任务说明+PR 测试作隐藏验收+gold 补丁，
  来源/许可证/裁剪范围见各题 `fixtures/eval/real*/SOURCE.md`，
  manifest 标注 source_url/license/base+head commit/核验日期。
  既有测试口径按仓库布局在 manifest `existing_tests` 声明
  （unittest discover / 函数式 `eval/run_function_tests.py` / src 布局 pythonpath）。
- 建集验收四步：①基线既有测试在案 ②隐藏验收基线必失败 ③gold 补丁后必通过
  且既有测试无新增失败 ④gold 补丁后自家功能门必过（契约合成与 gold 一致性，
  real5 P0 新增：场景 base 不落键时 gold 也过不了功能门，前三项查不出来）。
- gold 补丁与隐藏验收仅供建集验收与独立判分；Agent 运行时只读 repo 副本，
  gold/隐藏验收在其运行路径上不可见。2026-12-23 开发集八题全过（smoke1 无 gold，由 mock 闭环覆盖；
  real1 既有 695→gold 后 696、real2 函数式 14、real3 既有 207、real4 既有 47、real5 既有 120，均无新增失败）。
- 首次运行计分：run_eval 结果文件已存在拒绝覆盖；失败按十类分类记录。
- 冻结盲测 4 题已密封：确定性 tar.gz+sha256 冻结+解封记账，建集验收 4/4 PASS
  （既有合计 203/隐藏 19），未解封未计分，协议见 docs/blind-eval-protocol.md。
  公开提交包不含密封包，队内保存。

## 下一里程碑缺口

- 真实模型联调：已用练兵模型 Qwen3.8-27B（非指定模型）在 RTX 5090 上真跑核心五题（见状态栏，混合版本累计）；指定模型公布后按 deploy/ 部署探针真机适配复跑；240 版同版本全量与消融已于 2026-12-24 练兵真跑（见状态栏与技术报告 §5）。
- 自测集：开发集 8 题（冒烟 3+真实 PR 核心 5）+盲测 4 题密封已建；压力层未建。

## RepairLoop 深化（2026-12-23 路3）

- 失败指纹止损：失败归一化为指纹（类别+双门状态+新增失败集+缺失符号+错误类型，
  剥离路径/行号噪声）；同指纹第 2 次出现判修复无进展，停扩候选/停修复轮，
  判定入 summary `repair.stop_decisions` 与 ledger。换写法撞同一坑也止损
  （精确重复补丁另有 duplicate_candidate 拦截）。
- 观察遮蔽：长日志喂回模型前遮蔽中段噪声，保留头部+证据行
  （FAIL/ERROR/Traceback/断言/汇总）+尾部收尾行，重复行折叠计数，
  省略量如实标注；遮蔽统计入 summary `repair.masked_observations`。
  executor 输出截断同走此逻辑，不再头尾对半砍丢中段失败行。
- 预算改策略：`--resource-weight 0-1`（默认 0.3，env `AGENT_RESOURCE_WEIGHT`）
  表示资源开销在评分中的权重，公布后调档。扩候选余量门槛=0.20+0.50×权重
  （默认 0.35 与触发式定版一致）；余量分 abundant/normal/tight/critical 四档，
  预算越低候选上限/修复轮/观察长度越收紧，critical 档停探索收尾保部分分。
  策略历史入 summary `repair.policy_history`。

## 消融开关（2026-12-23 路2，协议见 docs/技术报告骨架.md §5）

| 配置 | 跑法（在统一 CLI 上加） | 语义 |
|---|---|---|
| A 完整系统 | （默认，不加） | 触发式扩候选+指纹止损+双门 |
| B 单次强基线 | `--candidates off` | 单次生成，其余同 A |
| C 无指纹止损 | `--fingerprint-stop off` | 指纹照记、本应止损记 `repair.would_stop_decisions`，不真停；预算/重复/轮次上限保留 |
| D 无双门 | `--gates off`（仅评测用） | 双门照跑仅观测（`gates.observational_only`），不扩/不选优/不判完成，首个已应用候选直交 |

每次运行配置入 summary `ablation`（非协议组合记 `custom`，不许冒充 A/B/C/D）、
report 与 ledger。D 的 `completed` 仅表示已交付、不表示验收通过，
观测到的门失败与新增失败如实入 notes/`tests.new_failures` 供算破坏率/假过率。
默认 A 行为不变，回归测试 `tests/test_ablation.py`（12 题，含 A 对照组）。

## 赛题一统一接口（2026-12-23校准）
三脚本根目录：install.sh / start_model.sh（转发deploy，parser写死+探针）/ run_agent.sh。
`./run_agent.sh --repo-path /workspace/repo --task-file /workspace/task.md --output-dir /workspace/output`
代码修改同步保留在repo-path（保留.git），output生成agent.log+summary/report/patch/ledger/budget，退出码0/2/3/4/5反映状态。容器构建Dockerfile，权重记录MODEL_WEIGHTS.md，演示docs/运行演示案例.md。
