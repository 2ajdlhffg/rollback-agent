# 功能任务：为 more-itertools 新增 subfactorial

仓库是 more-itertools（迭代工具库）。组合工具需要直接算出期望长度：
`math` 有 `prod`/`comb`/`perm` 对应 `product`/`combinations`/`permutations`，
本库已有 `multinomial` 对应 `distinct_permutations`，但 `derangements`
（错排）还没有对应的计数函数。请新增：

- 函数 `subfactorial(n)`：返回 n 个元素无不动点排列（错排）的个数，
  即 `derangements` 对 n 个不同元素产出的个数。
  例：`subfactorial(0) == 1`、`subfactorial(1) == 0`、
  `subfactorial(2) == 1`、`subfactorial(3) == 2`、`subfactorial(4) == 9`、
  `subfactorial(7) == 1854`。大 n 须精确（整数），不能用浮点近似。
- 负数抛出 `ValueError`；非整数（如 float、str）抛出 `TypeError`。
- 新函数须可从包顶层导入：`from more_itertools import subfactorial`，
  并同步类型存根（.pyi）与 `__all__`，与库内其他函数保持一致。
- 不得改变既有函数的行为。既有测试：
  `python3 -m unittest discover -s tests -p 'test_*.py'`
