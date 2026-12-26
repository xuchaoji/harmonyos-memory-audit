# 样例报告（合成数据）

这里的三份文件由测试夹具（假设备、假进程、假堆快照）生成，**只用于演示输出格式**，
不要当作真实应用的分析结论。

- `sample_report_synthetic.md`：`collect_mem.py` 的完整占用报告格式（总览 / 官方分类 / 映射级明细 / 诊断）。
- `sample_leakwatch_report_synthetic.md`：`leak_watch.py` 检测到“ark ts heap 疑似增长”时的报告格式。
- `sample_heap_diff_synthetic.md`：`analyze_heap.py` 对比两份堆快照时，增长对象排行（LeakyComponent）的格式。
- `sample_resident_plan_synthetic.md`：`resident_advisor.py` 生成的常驻优化机会清单（P0/P1 证据→动作→验证）。
