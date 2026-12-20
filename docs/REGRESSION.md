# 历史运行与回归对比

![回归对比工作台实测](images/regression.png)

在运行中心选两个已结束的样例运行并指定先后。先选基线，再选当前；方向会影响「回归」和「已验证修复」的判定。用有缺陷样例当基线、正常样例当当前，可以演示相同验收标准下的差异，但不代表实际项目改过代码。

- `GET /api/runs/{current_id}/compare?baseline={baseline_id}` 返回 JSON。
- `GET /api/runs/{current_id}/compare.md?baseline={baseline_id}` 下载 Markdown，包含逐项判断依据、需求编号及两边的本地证据链接。
- 对比同一运行会返回 422。任一运行还在排队或执行中会返回 409。
- 下载的 Markdown 不包含证据文件；离线分享时需要同时导出两轮的证据。

## 判定规则

只有在两次用例都用同一个需求编号和相同的预期标准完成，并且各有一份通过校验的截图证据时，才会用以下分类：

| 基线 → 当前 | 判定 |
| --- | --- |
| PASS → FAIL | 回归 `REGRESSION` |
| FAIL → PASS | 已验证修复 `FIXED` |
| FAIL → FAIL | 仍然失败 `STILL_FAILING` |
| PASS → PASS | 持续通过 `UNCHANGED_PASS` |

缺失用例、证据未通过校验、阻塞、取消或标准变化都不能算修复，会显示 `INCOMPARABLE` 和原因。只有部分用例可比时，运行级比较状态为 `PARTIAL`；比较只覆盖已记录的功能事实，不判断根因、性能变化或模型质量。若旧运行没有证据清单，重新运行对应样例后再比较。

## 验证 Markdown 导出

```bash
python -m unittest discover -s tests -p test_comparison_notes.py -v
```
