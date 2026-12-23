# 冻结盲测协议（blind set）

状态：已建集并冻结（2026-12-23，4 题）。本文只记规则与元数据口径，
不记任何盲测题的仓库、功能、文件或验收细节；细节只存在于密封包内。

## 1. 目的与位置

- 开发集（冒烟 3 + 真实 PR 核心 3）用于日常迭代，成绩天然偏乐观；
  盲测集用于版本冻结后的一次性诚实测量，防「对着开发集调参」。
- 密封包：`fixtures/eval/blind/blind{1..4}.tar.gz`；
  登记：`fixtures/eval/manifest.json` 的 `blind_set.items`
  （只登记 id、包路径、sha256、许可证、层级、类型、来源类型、字节数）。
- 通用验收脚本：`fixtures/eval/blind/verify_blind.py`（不含题目细节）。

## 2. 题目来源规则

- 优先真实开源功能 PR 回退：快照取 PR 的 base（父）提交裁剪子集，
  文件与 base 逐字一致；任务说明由 PR 描述改写并补足可判定规格；
  隐藏验收取 PR 新增测试（改独立脚本入口，断言不弱化，
  规格导出的补充用例须在密封件 SOURCE 中标注）；
  gold 补丁为 PR 代码改动转 SEARCH/REPLACE 格式
  （docs/升版等非功能改动可不纳入，须在 SOURCE 标注）。
- 仓库须为纯 Python 小仓库，许可证 MIT / BSD / Apache-2.0，
  快照内保留 LICENSE；来源映射（PR 链接、base/head 提交、裁剪范围）
  只写在密封件内的 SOURCE.md，防污染对账。
- 类型为功能开发型（contract 型为主）；题组整体含相似符号扰动、
  不显眼路径（src 布局等）与「不得乱改相邻行为」的约束，
  具体分布不对外登记。
- 与开发集隔离：不得与开发集同仓库、同功能；不得共享关键文件、
  修复模板或验收测试。开发集仓库名单见 manifest `tasks`。

## 3. 密封方式

- 每题一个确定性 tar.gz 密封包（文件排序、mtime/uid/gid 归一），
  包内含 `TASK.md`、`SOURCE.md`、`gold.patch`、`meta.json`、
  `repo/`（base 快照）、`hidden/test_acceptance.py`，
  个别题含自带既有测试运行器（口径写在 meta/SOURCE）。
- manifest 只登记整包 sha256 与元数据，不登记任务细节；
  开发期不解包、不 grep 包内容、不把细节写进证据链/账本/回报
  （只许写数量、哈希、验收 PASS/FAIL 与测试数）。
- 完整性校验：`python3 fixtures/eval/blind/verify_blind.py`
  先核 sha256 再在临时目录解包验收，跑完即删，输出只报
  id + PASS/FAIL + 既有/隐藏测试数。哈希不符即密封失效，
  该题作废并按第 7 节处理，不得「修好再测」。

## 4. 建集验收（三步，入集门槛）

每题入集前必须全过，缺一不得入集：

1. 基线既有测试通过且测试数 > 0（口径见密封件 meta 的
   `existing_tests`：unittest / function runner / 自带运行器）；
2. 隐藏验收在基线必失败（证明题目未被快照预先满足；
   若默认实现已能蒙混，须把判别条件写进任务契约再验）；
3. gold 补丁应用后隐藏验收必通过，且既有测试仍通过、数量不变。

2026-12-23 建集验收结果：4/4 PASS（既有测试合计 203，
隐藏验收合计 19；逐题数字见当次运行输出，不在此展开）。

## 5. 解封条件与首次运行计分

- 解封前置条件（全部满足才可解封）：
  ① 待测版本冻结（代码与配置定版，记录版本号/提交）；
  ② 开发集强基线对比已跑完（见第 6 节）；
  ③ 解封决定与时间记入项目账本。
- 解封后统一运行：临时目录解包，按 meta 构造与开发集同口径的
  任务条目（repo/task/hidden/existing_tests），每题跑
  `--candidates off`（单次生成强基线）与 `--candidates triggered`
  （全量）两种模式，隐藏验收在 agent 产出仓库上判定。
- 首次运行计分：每种模式的第一次完整运行即为正式成绩，
  结果文件已存在拒绝覆盖（`eval/run_eval.py` 同口径）；
  环境故障（见失败分类 `environment`）且未产出任何候选时，
  可修复环境后重跑并标注非首次、注明原因；其余情况重跑
  只作诊断，不替换正式成绩，防挑最好一次。
- 解封即消耗：跑过的盲测题转为开发集材料（可公开复盘），
  下一轮诚实测量须按本协议新冻结一批，不得复用已解封题计分。

## 6. 强基线与指标

- 强基线 = 单次生成（`--candidates off`：一次生成、无扩候选），
  与触发式全量同题、同模型、同预算对比。
- 每题每模式记录：隐藏验收是否通过、新增回归失败数、失败分类、
  候选数、模型调用数、token、耗时（`eval/run_eval.py` 输出字段口径）。
- 汇总只报：成功率、回归率、token/耗时中位数、失败分类分布；
  契约型与描述型分开统计，盲测与开发集分开统计，不混算。

## 7. 污染与作废

- 开发期任何人/agent 读到某题细节（解包、grep、日志泄漏、
  细节进了账本/提示词），该题即污染：作废并换新题重新冻结，
  不得继续计分；污染事件只记数量与哈希前缀。
- 密封包哈希与 manifest 不符、gold/隐藏验收被改动，同样作废。
- 换题须重走第 2–4 节并更新 manifest 哈希与冻结日期。

## 8. 失败分类（十类，与代码对齐）

分类集合与 `rollback_agent/gates.py` 的 `FAILURE_CLASSES`、
manifest `scoring.failure_classes` 完全一致；每题每模式的
`summary.json.failure_class`（`eval/run_eval.py` 透传）取其一，
成功为 `null`。判定口径：

| 分类 | 含义 |
| --- | --- |
| `model_format` | 模型输出无法解析为补丁/计划（格式错误） |
| `edit_rejected` | 补丁被编辑护栏拒绝（不唯一、语法、路径逃逸等） |
| `functional_gate` | 候选已应用但功能门未过（契约符号/导入/验收证据不足） |
| `regression_gate` | 功能门过但回归门未过（既有测试新增失败） |
| `static_check` | 静态检查未过（语法/导入等硬伤） |
| `budget_exhausted` | token/调用/时间预算耗尽 |
| `environment` | 环境故障（模型服务、测试入口、依赖缺失等） |
| `no_candidate` | 无可用候选产出 |
| `duplicate_candidate` | 候选与已试补丁重复被拦截且无新候选 |
| `unknown` | 以上皆不匹配（须在复盘中归因，占比高说明分类需修订） |

注：`classify_failure`（gates.py）负责终局归类；
`model_format` / `edit_rejected` / `duplicate_candidate`
同时以失败指纹记入 ledger，供修复循环止损与复盘对账。
