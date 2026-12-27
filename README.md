# harmonyos-memory-audit

> HarmonyOS / OpenHarmony 应用内存分析、常驻内存优化与内存泄漏修复 skill。
> 目标：把“哪些东西占了多少内存”拆到可执行的粒度，并完成定位、修复、回归闭环。

版本：1.2（开发中）
适用：DSH 以及任何能读取 `SKILL.md` 的 agent；核心分析仅需 Python 标准库，PDF 为可选功能。

---

## 1. 安装

安装后可在 DSH 技能目录检查：

```bash
ls ~/.dsh/skills/harmonyos-memory-audit
```

其他环境：把整个目录放进对应框架的 skills 目录即可（`SKILL.md` 与 `scripts/`、`data/`、`references/` 保持同级）。
请保留完整目录，不要只复制单个脚本。使用仓库工作副本时，在仓库根目录执行下方命令。

### 统一审计入口

```bash
S=./scripts
# 在线：先预检。full 做单进程采集、常驻建议以及可选的源码扫描，不触发 GC。
python3 $S/audit.py --mode full --bundle com.example.app --source ./entry --out ./audit-full
python3 $S/audit.py --mode quick --bundle com.example.app --out ./audit-quick
python3 $S/audit.py --mode multi --bundle com.example.app --out ./audit-multi
python3 $S/audit.py --mode leak --bundle com.example.app --samples 15 --warmup 3 --interval 5 --scenario '重复开关页面' --out ./audit-leak
# 显式请求一次 GC，会改变目标进程状态；不要用于自然峰值采样。
python3 $S/audit.py --mode gc --bundle com.example.app --out ./audit-gc

# 离线：不访问 HDC。每条命令使用新目录；省略 --out 自动生成。
python3 $S/audit.py --mode offline --offline ./raw-saved --out ./audit-offline
python3 $S/audit.py --mode resident --before base/mem.json --after peak/mem.json
python3 $S/audit.py --mode compare --before base/mem.json --after fixed/mem.json
python3 $S/audit.py --mode static --source ./entry
python3 $S/audit.py --mode heap --before before.heapsnapshot --after after.heapsnapshot --low-memory
python3 $S/audit.py --mode graph --before after.heapsnapshot --target-id 123
```

输出 `audit.json`（步骤、退出码、相对路径、执行状态）、合并 `report.md`、分步数据和日志。`COMPLETE` 是所选步骤执行完毕，**不等于没有泄漏**；`PARTIAL` 需读各步骤限制；失败返回 2。`full --offline DIR` 可结合 `--source DIR` 联合分析。`quick` 在线跳过映射明细和扩展查询，通常为 PARTIAL。多设备时显式传 `--serial`。

- **多进程**：`collect_mem.py --bundle ... --all-processes` 同样可用。按可见包名和 `包名:子进程` 匹配；独立名称的服务可能遗漏。逐个采样并非同一时刻。看 `multi.json` 中每项覆盖 PID；缺失或异源只给小计，不相加 RSS 或图形缓冲。单进程数据在 `pid-*/mem.json`。
- **趋势**：`--warmup` 从总次数中剔除，之后至少留 4 次。`analysis.total.phase` 和 `analysis.metrics[分类].phase` 分别表示预热、平台、回落、持续增长等；查看实际时间斜率、回落率与原始序列。直接用 `leak_watch.py` 可调 `--plateau-kb`、`--min-slope-kb-s`、`--recovery-ratio`。GC 对比仅证明请求未报错，不能保证回收完成。
- **堆统计**：`--low-memory` 用 SQLite、临时文件和额外时间换取更小内存。确保 `TMPDIR` 是空间充足的私有目录。单字符串或快照头限制 16 Mi 字符。统计模式不分析边的引用语义。
- **引用图**：`heap_graph.py` 要求标准 JSON，rawheap 先转换。默认第一节点为根，或使用 `snapshot.root_index` 数组偏移。排除弱边和不可达节点，通过支配树计算 retained size，目标按对象 ID 返回最短强引用路径；ID 不是数组下标。路径省略字符串表内容，需对照原始快照。图分析需全量内存，不支持 `--low-memory`，不能将父子节点保留大小相加。
- **静态扫描**：16 条规则，根据类、块、句柄、事件和回调尝试配对，过滤注释及字符串。别名、模板插值、跨文件清理和条件执行需人工核验。

### 可选 PDF

在装有 Pango、中文字体（例如 Noto Sans CJK SC）的独立 Python 3.12+ 环境中运行：

```bash
python -m pip install 'weasyprint>=67' 'markdown-it-py>=4'
python scripts/render_pdf.py audit-full/report.md --out audit-full/report.pdf
```

也可在统一入口加 `--pdf`。转换禁用原始 HTML、活动链接和外部资源，不自动脱敏。报告、日志、源码片段和快照均应留在私有目录，分享前人工检查。

## 2. 目录

```
SKILL.md                        流程与硬规矩（agent 入口）
README.md                       本文件
scripts/collect_mem.py          采集 + 解析 hidumper/smaps → 完整占用报告
scripts/heap_capture.py         只拉取本次新增且大小稳定的快照（由 collect_mem 调用）
scripts/analyze_heap.py         ArkTS 堆快照按对象类型统计 + 前后对比
scripts/leak_watch.py           hidumper 周期采样，判定单调增长/疑似泄漏
scripts/scan_patterns.py        源码静态扫描（高风险内存写法）
scripts/diff_mem.py             对比两份 mem.json（修复前/后）
scripts/resident_advisor.py     常驻内存优化顾问（读 mem.json 生成 P0/P1/P2 机会清单）
scripts/preflight.py            环境预检（设备/PID/debug/工具 + 下一步命令）
data/leak_patterns.json         静态扫描规则（含修复建议）
references/memory-categories.md 指标口径、分类含义、数据源限制
references/leak-playbook.md     泄漏模式、优化清单、回归基线、命令速查
RUNBOOK.md                      照做版速查（弱模型/人照着做）
examples/                       合成样例报告（只演示格式）
```

脚本会生成一份完整报告（`report.md`）。如果需要独立的原始命令输出，仍会保存。

### 采集状态与离线测试

先检查退出码，再读 `mem.json` 的 `summary.capture_status`。`COMPLETE` 表示有官方分类和映射，且请求的堆快照未报告失败，不保证所有可选扩展可用；`PARTIAL` 仅使用已取得的数据；`FAILED` 表示没有有效 PSS，退出码 2，禁止作为基线。原 `summary.status` 仍保存进程状态。

总量逐项优先使用 rollup、映射、官方分类，来源见 `metric_sources`。`hidumper_pss_kb` 和 `mapped_pss_kb` 分列，不可相加；缺失值为 `null`。趋势中断退出码 2，保留已采样数据但不下结论。导出堆快照需可读取设备 `ls -ln` 清单，JSON 仅做首尾检查，完整解析另用 `analyze_heap.py`。

仓库根目录运行 `python3 -B -m unittest discover -s tests -v`，使用合成数据与模拟 HDC，不需要设备。

## 3. 依赖

| 依赖 | 必需 | 用途 |
|---|---|---|
| Python 3.9+ | 是 | 核心脚本（低内存模式需 sqlite3；PDF 依赖见上文） |
| hdc | 采集时必需 | 连接鸿蒙设备/模拟器；也可用离线目录模式绕开 |
| 调试证书签名的应用 | 部分功能 | `--mem-smaps`、`--mem-jsheap`（堆快照）要求 `appProvisionType = debug` |
| rawheap_translator | 可选 | 解析 `.rawheap`（SDK toolchains 或设备 `/bin/rawheap_translator`） |
| DevEco Studio / devecocli | 可选 | 查看堆快照引用链（Retainers）、Native Allocation、官方可视化结果 |

## 4. 快速开始

```bash
S=~/.dsh/skills/harmonyos-memory-audit/scripts

# 预检：设备/进程/debug 签名 + 下一步命令
python3 $S/preflight.py --bundle com.example.app

# 完整占用快照（连接设备）
python3 $S/collect_mem.py --bundle com.example.app --out /tmp/mem-before

# 常驻内存优化清单（基线；可加 --peak /tmp/mem-peak/mem.json、--budget-mb 150）
python3 $S/resident_advisor.py /tmp/mem-before/mem.json --out /tmp/resident-plan.md

# 同时导出 ArkTS 堆快照（可选）
python3 $S/collect_mem.py --bundle com.example.app --out /tmp/mem-before --jsheap

# 离线分析（把之前保存的 hidumper_mem.txt / hidumper_smaps.txt / proc_smaps.txt 等放在一个目录）
python3 $S/collect_mem.py --offline ./raw-saved --out /tmp/mem-offline

# 泄漏趋势：运行期间反复操作目标场景
python3 $S/leak_watch.py --bundle com.example.app --samples 10 --interval 5 \
  --scenario "进出详情页 20 次" --out /tmp/leakwatch

# ArkTS 堆快照单次 / 对比
python3 $S/analyze_heap.py before.heapsnapshot
python3 $S/analyze_heap.py before.heapsnapshot after.heapsnapshot --out heap-diff.md

# 修复前后占用对比
python3 $S/diff_mem.py before-out/mem.json after-out/mem.json --out diff.md

# 静态扫描（找入口线索）
python3 $S/scan_patterns.py ./entry/src/main --min-severity medium --out scan.md
```

## 5. 输出：`collect_mem.py`

```
<out>/
  report.md            人读报告
  mem.json             全量结构化数据（meta/summary/hidumper_categories/smaps_groups/...）
  smaps_groups.csv     全量占用分组（category,name,count,pss,rss,uss,size,...）
  raw/
    hidumper_mem.txt                hidumper --mem <pid>
    hidumper_smaps.txt              hidumper --mem-smaps <pid>
    hidumper_smaps_v.txt            hidumper --mem-smaps <pid> -v
    hidumper_mem_{ashmem,dmabuf,gpumem,arktsheap}.txt
    proc_smaps.txt / proc_smaps_rollup.txt / proc_status.txt
    bm_dump.txt / ps.txt
    jsheap-*（--jsheap 时拉取的堆快照）
    meta.json / notes.json
```

`report.md` 包含：

1. **目标与采样条件**：包名/PID/设备/时间/debug 状态/数据来源；
2. **总览**：PSS、RSS、USS、SwapPSS、VmHWM/VmSize、线程数；
3. **官方分类占用**（`hidumper --mem`）：每个类别 PSS、占比、私有/共享/Swap、native heap 子项（jemalloc/brk/musl）；
4. **具体占用清单**（`smaps` 映射级）：Top N 明细（类别 + 名称/路径 + 映射数 + PSS + 占比 + RSS + USS）；按类别汇总；`.so` 库单列；匿名区 `[anon:*]` 单列；完整清单在 CSV；
5. **附加明细**：ashmem/DMA/GPU/ArkTS 堆概览摘要（原始输出在 raw/）；
6. **自动诊断线索**与下一步。

“具体是哪些东西占了多少内存”的拆解层次：

| 层级 | 回答的问题 | 数据来源 |
|---|---|---|
| 官方分类 | ArkTS 堆 / native 堆 / 图形 / DMA 各多少 | `hidumper --mem` |
| 映射/库/匿名区 | 哪个 `.so`、哪个 `[anon:*]`/`[heap]`、哪个 `/dev/ashmem/*` 占了多少 | `hidumper --mem-smaps` / `/proc/<pid>/smaps` |
| ArkTS 对象类型 | 哪个构造器/字符串/闭包占多少、前后谁涨了 | `hidumper --mem-jsheap` + `analyze_heap.py` |
| 引用链/保留大小 | 谁持有这个对象 | `heap_graph.py` 或 DevEco Profiler |

## 6. 限制与注意

- `hidumper --mem-smaps`、`--mem-jsheap` 只适用于调试证书签名的应用；普通发布包只能拿到 `hidumper --mem` 分类（以及可读的 `/proc/pid/smaps`，若有权限）。
- 不同 API/设备版本上，`--show-ashmem/--show-dmabuf/--show-gpumem/--show-arktsheap` 的支持程度不同；采集脚本会逐个尝试并把失败记录在 `notes.json`。
- `analyze_heap.py` 只统计对象自身大小，引用链与保留大小由 `heap_graph.py` 分析。
- 脚本是辅助工具，泄漏与修复结论必须按 SKILL.md 的证据规则，经场景复测验证。
- 堆快照可能包含用户数据字符串，请勿上传到公共网络。

## 6.5 常驻优化流程（v1.2 起）

1. `collect_mem.py` 取冷启动静置 30 秒基线（有预算可给 `--budget-mb`）。
2. `resident_advisor.py <mem.json> [--peak <peak.json>] [--budget-mb N]` 生成优化机会清单：
   基线概况、Top 占用、峰值增量、P0/P1/P2（证据 → 动作 → 验证方式）、执行顺序。
3. 一次只改一项/一组强相关代码 → `collect_mem.py` 同条件复测 → `diff_mem.py` 前后对比。
4. 验收：对应分类 PSS 下降、峰值不恶化、功能正常；没有复测不得宣称优化成功。
5. 优先级为按占比的启发式（P0 ≥ 25%、P1 ≥ 12%），不构成泄漏判定或收益承诺。

## 7. 自检

```bash
python3 -m py_compile ~/.dsh/skills/harmonyos-memory-audit/scripts/*.py
# 有设备时：确认预检输出与下一步命令
python3 ~/.dsh/skills/harmonyos-memory-audit/scripts/preflight.py --bundle <包名>
```

离线回归（无需设备）：准备一个目录，放入 `hidumper_mem.txt`、`hidumper_smaps.txt`/`proc_smaps.txt`、`proc_status.txt`、`proc_smaps_rollup.txt`，执行：

```bash
python3 scripts/collect_mem.py --offline <dir> --out /tmp/memcheck
```

检查 `report.md` 是否包含总览/分类/Top 明细/类别汇总，`smaps_groups.csv` 行数是否与分组数一致。

## 8. 变更记录

- 1.2（2026-12-26）：新增 `resident_advisor.py` 常驻优化顾问；SKILL 扩充流程 D（定基线/预算 → 生成清单 → 逐项实施 → 复测验收）；RUNBOOK 增加 2.5 常驻优化；补充合成样例。
- 1.1（2026-12-26）：增加 `preflight.py` 环境预检、`RUNBOOK.md` 照做版、`examples/` 合成样例，以及 SKILL 的“照做模式”和失败处理入口。
- 1.0（2026-12-26）：首版。采集与完整占用报告、ArkTS 堆快照统计/对比、泄漏趋势观察、静态高风险模式扫描；引用 hidumper 官方命令与堆快照格式说明。

## 9. 参考

- hidumper：<https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/hidumper>
- ArkTS 内存泄漏故障模式：<https://developer.huawei.com/consumer/cn/doc/doccenter-app-quality/bpta-overview-of-arkts-memory-leaks-overview>
- rawheap-translator：<https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/rawheap-translator>
