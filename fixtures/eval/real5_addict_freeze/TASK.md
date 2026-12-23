# 功能任务：addict Dict 增加 freeze/unfreeze

仓库是 addict（属性访问的 dict）。`Dict` 访问不存在的属性会
自动建空子 Dict，拼写错误被静默吞掉。请新增冻结开关：

- `d.freeze()` 后，访问不存在的键（含嵌套子 Dict 的不存在键，
  如冻结顶层后 `d.inner.missing`）抛 `KeyError`，不再自动建键；
  已存在的键仍可正常读写。
- 冻结后给新键赋值（`d.newKey = v`）抛 `KeyError` 且不写入；
  给已存在的键赋值仍允许。
- 只冻结某个子 Dict（如 `d.inner.freeze()`）不影响顶层：
  `d.missing` 仍自动建空 Dict，`d.inner.missing` 抛 `KeyError`。
- `d.unfreeze()` 后恢复原行为（缺失键自动建空 Dict、可加新键）。
- 不得改变未冻结时的既有行为。既有测试：
  `python3 -m unittest test_addict`
