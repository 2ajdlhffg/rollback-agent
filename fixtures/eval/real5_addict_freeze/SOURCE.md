# 来源与核验（real5_addict_freeze）

- 真实 PR：mewwts/addict#130「Intro'd freeze/unfreeze」
  https://github.com/mewwts/addict/pull/130
  2026-12-23 经 GitHub API 核验：merged 2020-11-19，
  base `36ef083ecac4ae0eecda902be03627c54a92b425`，
  head `07b501bbd436c10a52b4c207ff27da26c853c090`。
- 许可证：MIT（快照内 `repo/LICENSE`，GitHub SPDX: MIT）。
- 快照：base 提交裁剪子集（`addict/` 全包 + `test_addict.py` +
  LICENSE/README/setup.py）；快照文件与 base 逐字一致，未改动。
- 任务说明：由 PR 描述改写，补足可判定规格（冻结范围、错误类型）。
- 隐藏验收：`../hidden/test_acceptance_addict_freeze.py`，取 PR 新增
  4 个 freeze 测试方法原文（self.dict_class 换 Dict），改独立入口。
- gold 补丁：PR 对 `addict/addict.py` 的全部代码改动转
  SEARCH/REPLACE 格式。
- 依赖：纯标准库。既有测试 120 个（test_addict）。
