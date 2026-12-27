---
name: harmonyos-memory-audit
description: 分析和优化 HarmonyOS/OpenHarmony 应用（ArkTS + Native）的内存：输出完整占用明细（hidumper 分类、smaps 映射/库/匿名区、ArkTS 堆快照对象类型、泄漏趋势），判定常驻内存与内存泄漏，定位到具体模块/对象/代码，并给出修复与验证闭环。产出 Markdown 报告、CSV 全量清单与 JSON 数据。
whenToUse: 用户要求分析鸿蒙应用内存占用、输出内存占用明细（哪些库/映射/对象占了多少）、优化常驻内存、排查或修复内存泄漏、对比修复前后内存、判断某分类（ArkTS/native/GL/Graph/DMA/ashmem）是否异常、生成内存报告时。
---

# HarmonyOS 应用内存分析、优化与泄漏修复

把「采集 → 完整占用拆解 → 判泄漏 → 定位对象/代码 → 修复 → 回归」固化成可重复流程。
适用对象：HarmonyOS NEXT / OpenHarmony 的 ArkTS + Native 应用。

```
SKILL.md
scripts/collect_mem.py     采集 + 解析 hidumper/smaps → 完整占用报告
scripts/analyze_heap.py    ArkTS 堆快照（.heapsnapshot/.rawheap）按对象类型统计与前后对比
scripts/leak_watch.py      hidumper 周期采样，判断单调增长/疑似泄漏
scripts/scan_patterns.py   源码静态扫描（定时器/监听/Image/NAPI 等高风险模式）
scripts/diff_mem.py        对比两份 mem.json（修复前/后、版本 A/B）
scripts/resident_advisor.py 常驻优化顾问：读 mem.json 生成 P0/P1/P2 优化机会清单
scripts/preflight.py       环境预检：设备/PID/debug 签名/可选工具 + 下一步命令
data/leak_patterns.json    静态扫描规则（含修复建议）
references/memory-categories.md   指标口径、分类解释、数据源限制
references/leak-playbook.md       ArkTS/Native/图形泄漏模式、优化清单、回归基线
RUNBOOK.md                 照做版速查（给弱模型/人：命令、判断表、失败处理、验收清单）
examples/                  合成样例报告（只演示格式）
```

## 0.5 照做模式（弱模型 / 人先看这里）

优先用 `python3 scripts/audit.py --mode full --bundle <包名> --out <新目录>`，在线自动预检。`quick` 只采核心指标，`multi` 汇总可见主子进程，`leak` 监测趋势，`gc` **仅在明确需要干预进程时**请求一次 GC 并做前后对比。离线模式 `offline/resident/compare/static/heap/graph` 示例见 README。按 `audit.json` 逐步核验，`--pdf` 可选，先检查报告隐私。不要把执行成功等同于审计通过。

先检查命令退出码。`summary.capture_status=FAILED` 不得对比；`PARTIAL` 仅报告可用项；`null` 不是零。通过 `summary.metric_sources` 确认每个指标口径。`analysis.status=INVALID_SEQUENCE` 或 `INSUFFICIENT_DATA` 时不作趋势判断；`SUSPECTED_GROWTH` 只代表疑似增长，不证明泄漏。

本 skill 同时覆盖两类目标：**① 常驻内存优化**（稳定态/峰值占用高）和 **② 内存泄漏**（重复操作后只增不减）。
不要只做泄漏，也不要把两者混为一谈。不要一上来自由发挥，按顺序做，每一步都有脚本替你判断：

1. **预检**：`python3 scripts/preflight.py --bundle <包名>`，按输出状态行动：
   `READY_FULL`（设备+进程+debug，可做完整流程）、`READY_PARTIAL`（只能保证分类）、
   `NO_DEVICE`/`NO_HDC`（只能离线/静态）、`NO_PID`（先启动应用）。输出里直接给了下一步可复制命令。
2. **完整占用**：`collect_mem.py` → 打开 `report.md` → 按第 2 节输出契约逐项交付。
3. **常驻优化**（用户目标是降低占用时）：`resident_advisor.py <mem.json> [--peak <peak.json>] [--budget-mb N]`
   → 得到 P0/P1 机会清单 → 每轮只改一项 → `collect_mem.py` 复测 → `diff_mem.py` 对比。详见第 6 节流程 D。
4. **判泄漏**：`leak_watch.py` → 按下表 / RUNBOOK 第 3 节判断；对象级用 `analyze_heap.py`。
5. **修复**：`scan_patterns.py` 找候选 → 小改 → `collect_mem.py` 复测 → `diff_mem.py`。
6. **任何失败**：查 `RUNBOOK.md` 第 8 节“常见失败 → 下一步”；仍无法运行时分析，就交付已有数据 +
   静态结果，并在首行写明“未做运行时验证”。

**弱模型/人最容易犯的错（禁止事项）**

- 不跑 preflight 就猜设备状态、猜命令。
- 把 release 包的 `--mem-smaps` 空输出当成“没有占用”（实际是不可用）。
- 把“内存高”、文件页缓存/代码段增长直接说成泄漏。
- 没复测就写“已修复”。
- 编造包名、PID、对象名、库名、数字。
- 只拿到静态扫描结果就下泄漏结论。

完整照抄流程见 `RUNBOOK.md`；报告长什么样见 `examples/`（合成样例，仅演示格式）。

## 0. 硬规矩

1. **“内存高”≠“泄漏”**。单次快照只能说明占用构成；泄漏必须有“重复操作后只增不减”的时序证据或对象级证据。
   常驻内存优化的目标是降低稳定态/峰值占用，只需要占用构成与前后对比，不要求有增长趋势。
2. **每个数字标明来源**：PSS/RSS/USS/VSS/HWM、hidumper 分类、smaps 映射、堆快照 self size 的统计口径不同，不能混用。`hidumper --mem <pid>` 与 HiDebug 接口的数据有差异（hidumper 包含图形内存；官方文档说明它们的数据来源涉及 `/proc/pid/smaps` 与 `smaps_rollup`），报告中注明。
3. **证据分级**：
   - 强：`hidumper --mem` 分类 + `smaps` 明细 + `smaps_rollup` 相互吻合；堆快照（GC 后）对比出现持续增长构造器；循环场景下同分类单调增长。
   - 中：单次占用占比异常高；静态扫描命中高风险写法；修复前后同场景数值明显下降。
   - 弱：仅凭一条静态命中或一次采样。
   报告结论按等级表述，不要把推测写成事实。
4. **缺少条件要明说**：没有设备 → 离线/静态分析并标注“未做运行时验证”；非调试包 → `--mem-smaps`、`--mem-jsheap` 可能被拒，改用 DevEco Profiler 或说明无法做；进程重启 → 趋势作废。
5. **不编造对象/路径**：写到“具体是谁占了内存”的每一行，都必须能在 `raw/` 里追溯到来源命令输出。
6. 不主动 force-stop 应用、不清用户数据、不把含用户字符串的堆快照上传到外网。

## 1. 能拿到什么（数据源矩阵）

| 想知道 | 手段 | 能看到的 | 前提/限制 |
|---|---|---|---|
| 进程总占用与官方分类 | `hdc shell hidumper --mem <pid>` | PSS/RSS/USS 的组成：GL、Graph、ark ts heap、native heap（jemalloc meta/heap、brk、musl）、.hap、AnonPage other、stack、.db、FilePage other、dev、DMA 等，每项 PSS/共享/私有/Swap/Heap | 任意进程；采到的是一次快照 |
| 具体是哪些库/映射/匿名区占了多少 | `hdc shell hidumper --mem-smaps <pid>`（聚合，同段合并）或 `-v`（逐段） | 每行：Size/Rss/Pss/Shared/Private/Swap/SwapPss/Counts/Category/Name | **仅调试证书签名应用**（`bm dump -n <包名> \| grep appProvisionType` 为 `"debug"`） |
| 更细的映射明细/兜底 | `hdc shell "cat /proc/<pid>/smaps"` + `smaps_rollup`/`status` | 每个映射段的 PSS/RSS/私有/共享/Swap，用于聚合成库、匿名区、ashmem、GPU/DMA 等 | 受进程/权限限制；非 debug 可能读不到 |
| ArkTS 堆对象级占用 | `hidumper --mem-jsheap <pid>` 导出快照；`analyze_heap.py` 聚合；DevEco Profiler / `devecocli profiler mem-analyzer jsleak` 看引用链 | 各构造器/节点的数量、self size；前后对比增长；retained size、引用链 | 需调试证书签名应用；文件输出到 `/data/log/faultlog/temp` |
| 图形/共享缓冲细节 | `hidumper --mem <pid> --show-ashmem/--show-dmabuf/--show-gpumem/--show-arktsheap` | ashmem 名称/大小、DMA buffer 名称、GPU 明细、主线程 ArkTS 堆概览 | 随 API 版本支持（ashmem/dmabuf API 20+，gpumem API 24+；不支持时命令无效，需记录） |
| Native 泄漏/越界 | ASan/LSan（编译期 `-fsanitize=address`）、DevEco Profiler Native Allocation；`devecocli profiler mem-analyzer trace native.htrace`（若可用） | 分配调用栈、泄漏报告 | 需 debug 包；ASan 有性能开销 |
| 实时曲线/可视化 | DevEco Studio Profiler | 时间曲线、堆快照导入/导出、Allocation、Native、ArkTS Heap | 需要 DevEco Studio 环境 |

> 分类粗细是分层的：`hidumper --mem` 给“类别总量”，`--mem-smaps` 给“具体映射/库/匿名区”，堆快照给“ArkTS 对象类型”，DevEco/引用链工具给“谁持有谁”。不要拿 smaps 去回答“哪个 JS 对象泄漏”。

## 2. 输出契约（每次分析必须包含）

最终报告（Markdown）至少包含以下 8 块；能采集就必须落盘，`collect_mem.py` 已自动生成前 6 块中的大部分：

1. **目标与采样条件**：包名、PID、设备、时间、是否 debug 包、场景说明、是否触发 GC/是否循环操作、数据来源。
2. **总览表**：PSS（核心）、RSS、USS、SwapPSS、VmHWM/VmSize、线程数、fd；有内存上限就写来源，没有就写“未取得”。
3. **官方分类占用表**：每个类别的 PSS、占进程 PSS%、私有/共享/SwapPSS、native heap 子项；并给出分类合计与总 PSS 的交叉校验。
4. **具体占用清单**：按 PSS 降序的“类别 + 名称/路径 + 映射数 + PSS + 占比 + RSS + USS”，默认 Top 40，**全量在 `smaps_groups.csv`**；再按类别汇总，`.so` 库单列，匿名区（`[anon:*]`/`[heap]`）单列。
5. **对象级明细（能拿到就给）**：ArkTS 堆快照 Top 对象类型（构造器、数量、self size、占比）；前后快照的增长排行。拿不到就解释原因与替代方案。
6. **判定与证据**：常驻是否偏高、是否存在泄漏、疑似分类/对象、置信度、还缺什么验证。
7. **建议与验证**：按证据给出优先级明确的修复项；附修复后同场景同指标的复测结果（没有复测就明确写“未验证”）。
8. **常驻优化计划（常驻优化任务必含）**：基线 PSS/预算、Top 占用、P0/P1/P2 机会（证据 → 动作 → 验证方式）、执行顺序；
   可用 `resident_advisor.py` 生成，禁止编造预算“超标”。

**输出示例骨架**（`collect_mem.py` 生成）：

```
## 1. 总览
| 指标 | 数值 |
| PSS（核心） | 48.9 MB |
...
## 2. 官方分类占用（hidumper --mem）
| 类别 | PSS | 占进程PSS | 私有 | 共享 | SwapPSS | 说明 |
| ark ts heap | 12.4 MB | 25.3% | ...
| native heap | 15.1 MB | 30.8% | ...（子项 jemalloc heap 12.8 MB）
## 3. 具体占用清单
| # | 类别 | 名称/路径 | 映射数 | PSS | 占比 | RSS | USS |
| 1 | AnonPage native heap | [anon] | 1 | 15.0 MB | 30.8% | ... |
| 2 | FilePage .so | /system/lib64/libark_jsruntime.so | 1 | 11.7 MB | 24.0% | ... |
...
```

## 3. 流程 A：完整占用快照（最先做）

```bash
S=~/.dsh/skills/harmonyos-memory-audit/scripts

# 0) 确认设备、进程、包名（多进程应用要对每个相关进程各跑一次）
hdc list targets
hdc shell "bm dump -n <包名> | grep appProvisionType"   # 期望 "appProvisionType": "debug"
hdc shell "ps -ef | grep <包名>"

# 1) 采集并分析（自动解析、校验、出报告）
python3 $S/collect_mem.py --bundle <包名> --out /tmp/mem-before
#   指定进程：     --pid <pid>
#   同时导出堆快照：--jsheap（加 --jsheap-raw 用 rawheap 格式）
#   只分析已保存数据：--offline <目录> --out <目录>
```

产物：`report.md`（人读报告）、`mem.json`（全量结构化）、`smaps_groups.csv`（全量占用分组）、`raw/`（所有原始命令输出与 `meta.json`/`notes.json`）。
默认报告展示 Top 40 明细；`--top N` 可调条数，`--full` 把全量明细写进报告。

**读法与下钻**

- 先看第 2 节分类：`ark ts heap` / `native heap` / `GL+Graph+GPU+DMA` / `AnonPage other` / 文件类各占多少，是否与场景预期一致。
- 再看第 3 节 Top 清单：`FilePage .so` 行直接回答“哪个库占了多少”；`AnonPage other` 的 `[anon:libc_malloc]`、`[anon:ArkTS Heap]`、`[heap]` 等回答“匿名内存是谁的”；`Ashmem`/`/dev/ashmem/<name>` 回答共享缓冲属于谁。
- 完整清单在 `smaps_groups.csv`，按 `pss` 列降序；不要只凭 Top 40 下结论。
- 交叉校验：`hidumper --mem` 分类合计 ≈ `smaps_rollup` 的 PSS；偏差大时报告会提示，需要查采样时刻/权限/口径，不要硬凑。
- 交叉验证：用 HideBug 的 `getPss()` 对照时注意 hidumper 含图形内存、接口可能不含（官方文档已说明差异）。

**降级路径**

- 非调试包 / `--mem-smaps` 失败：仍可使用 `hidumper --mem` 的分类；如果 `cat /proc/<pid>/smaps` 可读，`collect_mem.py` 会自动用它做明细；都不行就注明“映射级不可用”，改用 DevEco Profiler。
- 没有设备：把之前的 `hidumper_mem.txt`/`hidumper_smaps.txt`/`proc_smaps.txt`/`proc_status.txt`/`proc_smaps_rollup.txt` 放进一个目录，用 `--offline` 分析。

**判“常驻基线”**

冷启动进入首页后静置 30 秒（避免刚启动的瞬时波动）取一份快照作为基线；同一设备、同一版本、同一账号下比较。记录：PSS、ark ts heap、native heap、GL/Graph、AnonPage other、.so 列表。
**判“峰值”**：对列表滚动、大图浏览、页面切换分别取快照或看 DevEco 实时曲线峰值，与基线差值即场景增量。

## 4. 流程 B：内存泄漏判定（趋势）

```bash
python3 $S/leak_watch.py --bundle <包名> --samples 10 --interval 5 \
  --scenario "反复进出详情页 20 次" --out /tmp/leakwatch
```

- 采样期间操作应用反复执行**同一场景**（用 DSH 手机联动工具或请用户配合）；结束后看 `report.md`。
- 剔除 `--warmup` 后至少 4 次采样。先看 `phase` 是否为预热、平台或可回落，再结合增长阈值、相邻样本单调度和斜率判断持续增长。仅 `GROWING` 是增长候选。
- **必须先确认序列有效**：进程 PID 变化/重启、采样失败 → 工具会截断并标注，该次不能用于泄漏判断。
- 分类指向：
  - `ark ts heap` 涨 → 流程 C 的堆快照对比；
  - `native heap` 涨 → ASan/LSan、Native Allocation、NAPI 引用配对；
  - `GL/Graph/GPU` 涨 → 大图/纹理/PixelMap/Web 释放；
  - `DMA/ashmem` 涨 → `--show-dmabuf`/`--show-ashmem` 按 buf_name 对照；
  - 文件页 `.so/.hap/.db/FilePage other` 涨 → 多数是可回收页缓存或代码映射，不要直接判泄漏；看循环后是否回落、是否对应真实文件读写。
- 对照实验：同样操作次数下，加一组“静置不操作”的采样，排除应用自身后台/按需加载引起的自然增长。
- 只有“重复操作 N 次 + 已触发 GC 后仍增长”的堆对象，才算泄漏强证据。

## 5. 流程 C：定位到对象/代码

### 5.1 ArkTS 堆对象

```bash
# 触发 GC 后拍基线
hdc shell hidumper --mem-jsheap <pid> --gc
hdc shell hidumper --mem-jsheap <pid>
# 操作目标场景 N 次（例如反复进出详情页）...
hdc shell hidumper --mem-jsheap <pid> --gc
hdc shell hidumper --mem-jsheap <pid>

# 取最新导出文件（默认在 /data/log/faultlog/temp，文件名 jsheap-<pid>-<tid>-<ts>）
hdc shell "ls -t /data/log/faultlog/temp | grep jsheap-<pid> | head"
hdc file recv /data/log/faultlog/temp/<file> ./after.heapsnapshot
```

- 命令说明：`--mem-jsheap <pid>` 导出所有 JS 线程的堆快照，`-T <tid>` 指定线程；`--raw` 生成 `.rawheap`；`--gc` 只触发 GC；`--leakobj` 需应用先调用 `jsLeakWatcher.enable` + `watch`，输出 `leaklist-<pid>-<ts>`。均要求调试证书签名应用；详情与文件路径以设备实际输出为准。
- 快照文件名可能不带扩展名，导入 DevEco 前按内容重命名为 `.heapsnapshot`（`analyze_heap.py` 不依赖扩展名，只要内容是标准 heapsnapshot JSON）。
- 分析：

```bash
python3 $S/analyze_heap.py before.heapsnapshot --top 30
python3 $S/analyze_heap.py before.heapsnapshot after.heapsnapshot --top 30 --out heap_diff.md
# .rawheap：rawheap_translator before.rawheap before.heapsnapshot 后再分析
# 或 python3 analyze_heap.py before.rawheap（需 PATH/环境变量里有 rawheap_translator）
```

- `analyze_heap.py --low-memory` 可用临时磁盘统计自身大小。引用链与保留大小另用 `python3 scripts/heap_graph.py <快照> --target-id <对象ID>`，仅标准 JSON，全量加载，排除弱边，最短路径并不代表唯一持有者；结合 DevEco Profiler 复核。
- rawheap 转换：工具在 SDK 的 `toolchains/rawheap_translator` 或设备 `/bin/rawheap_translator`，用法 `rawheap_translator [rawheap_file] [heapsnapshot_file]`；设备上输出建议写 `/data/local/tmp/`。
- 判读：对比时先看 `object` 构造器（页面组件、Context、闭包）、`string`、`array`、`closure` 的增长；结合源码找“谁持有”。增长但操作后可回落的是 GC 未跑/临时峰值；反复触发 GC + 多轮循环仍增长才是泄漏。
- OOM 现场：ArkTS OOM 会自动生成 rawheap，位于 `/data/log/reliability/resource_leak/memory_leak/` 或 faultlog 相关目录，按设备实际查找；用 `rawheap_translator` 转 heapsnapshot。

### 5.2 源码静态排查（找入口，不代替运行验证）

```bash
python3 $S/scan_patterns.py <工程目录> --min-severity medium --out scan.md --json scan.json
```

命中项按严重度给出文件、行号与建议。订阅、定时器、媒体、NAPI 等按类、块、句柄或事件回调尝试配对；别名、跨文件清理、模板插值与实际执行路径仍需人工复核。

### 5.3 Native / 图形 / DMA

- Native 泄漏：DevEco Profiler Native Allocation 看分配栈；或在 CMake 里为 Native 目标加
  `-fsanitize=address -fno-omit-frame-pointer`（编译与链接），用 debug 包复现，查看 ASan/LSan 报告（退出时泄漏摘要通常输出到 hilog/日志）。ASan 有开销，不要用于性能测试。
- NAPI：`napi_create_reference` ↔ `napi_delete_reference`；`napi_create_threadsafe_function` ↔ `napi_release_threadsafe_function`；`napi_wrap` 的 dispose 回调里释放；`std::shared_ptr` 循环引用改 `weak_ptr`；C++ 容器（vector/map/cache）无上限增长是常见根因。
- 图形：`hidumper --mem <pid> --show-gpumem`（API 24+）、`--show-arktsheap` 看主线程 ark ts heap 概览；检查大图解码（指定 desiredSize/缩略图）、PixelMap/ImageSource `release()`、Web 组件与纹理缓存。
- 共享/DMA：`--show-ashmem`、`--show-dmabuf` 按 `buf_name`/`size` 对比前后快照；结合 `Ashmem`/`/dev/dma_heap/...` 的 smaps 行定位组件。

## 6. 流程 D：常驻内存优化（按证据下手）

常驻优化和泄漏修复分开做：这里针对“稳定态/峰值占用高”，**不要求单调增长**。先有基线（流程 A 的“常驻基线”），再按占用大头逐项优化；不要盲改。

### D1. 定基线与预算

- 基线：冷启动进入首页后静置 30 秒的 PSS 与分类（同设备、同版本、同账号），用 `collect_mem.py` 采集。
- 峰值：对首页滚动、大图浏览、页面切换等场景另采一份；用 `--peak` 对比出增量最大的分类。
- 预算：向用户确认目标（如 PSS ≤ N MB）；没有预算就不判断“超标”，按占用占比排序给出候选，**禁止编造超标结论**。

### D2. 生成优化机会清单

```bash
S=~/.dsh/skills/harmonyos-memory-audit/scripts
python3 $S/resident_advisor.py /tmp/mem-before/mem.json --out /tmp/resident-plan.md

# 有预算 / 有峰值快照时（可选）
python3 $S/resident_advisor.py /tmp/mem-before/mem.json --budget-mb 150 \
  --peak /tmp/mem-peak/mem.json --out /tmp/resident-plan.md --json /tmp/resident-plan.json
```

输出：基线概况、Top 占用（谁最占）、可选峰值增量、P0/P1/P2 优化机会（**证据 → 动作 → 验证**）、执行顺序、常见误区。
优先级是启发式（P0 ≥ 25%、P1 ≥ 12%，按当前 PSS 占比），只是候选顺序，不是泄漏判定，也不承诺收益。

### D3. 按证据选择动作（一次只改一项/一组强相关代码）

| 证据 | 优先动作 |
|---|---|
| ark ts heap 高/涨 | 清理定时器、emitter、监听、订阅；不要全局持有 Context/页面/PixelMap；全局缓存设上限和淘汰；页面销毁释放；长列表 `LazyForEach` + `@Reusable` + 合理 `cachedCount`；大 JSON 分块/流式处理；后台任务控制生命周期 |
| native heap 高/涨 | NAPI 引用配对释放；C++ buffer 复用并释放；第三方 native SDK 初始化/缓存做懒加载与上限；图像/媒体解码 session 用完释放 |
| GL/Graph/GPU 高/涨 | 图片按目标尺寸解码/缩略图；列表图片复用；及时 `PixelMap.release()`；Web 组件按需加载并释放；避免频繁创建大纹理 |
| DMA/Ashmem 高/涨 | 检查解码器/硬件 buffer 会话是否关闭；`--show-dmabuf`/`--show-ashmem` 对照 buf_name |
| stack 高 | 控制 Worker/线程数量，任务结束 `terminate` |
| FilePage/.so/.hap/.db 高 | 多数是代码映射/页缓存，不优先；确认是**自有 `.so`** 时才考虑延迟加载/精简依赖，系统库只作观测 |
| 首屏常驻高 | 非首屏模块延迟初始化/按需加载；启动后释放首屏临时对象；避免在 Ability 启动时创建大缓存 |

每轮只改一项（或一组强相关项），记录改了什么；不要一次性把清单全改，否则无法归因。

### D4. 同条件复测与验收

1. 用同一设备、同一版本、同一场景、同样的操作序列重新 `collect_mem.py`（峰值场景也用同样操作）。
2. `diff_mem.py before/mem.json after/mem.json --out diff.md` 对比总量、分类、明细；有峰值快照再跑一次 `resident_advisor.py --peak`。
3. 验收口径：对应分类 PSS 下降、峰值不恶化、功能无回归；没有复测就写“未验证”，不能宣布优化成功。
4. 把“冷启动静置 PSS、首页峰值 PSS、页面循环增量、后台驻留 PSS”写入项目回归基线，防止回退。

## 7. 流程 E：修复与回归（闭环）

1. 记录基线：`collect_mem.py`（静置）+ `leak_watch.py`（循环场景）或两份 GC 后 heapsnapshot。
2. 定位：`scan_patterns.py` 找代码入口 → 堆快照/Allocation/引用链确认持有者。
3. 修复最小改动，别顺手重构无关逻辑。
4. 复测：`collect_mem.py` 同条件再跑一份，用 `diff_mem.py` 出前后对比：

```bash
python3 $S/diff_mem.py before-out/mem.json after-out/mem.json --out diff.md --json diff.json
```

   泄漏场景再用 `leak_watch.py` 同循环次数复测，或重新抓 GC 后快照 diff（`analyze_heap.py`）。
5. 报告前后对比表：指标 | 修复前 | 修复后 | 变化 | 同设备同场景确认；未复测就写“未验证”，不得声称已修复。
6. 回归基线建议（项目自定阈值，写入 CI/自检脚本）：冷启动静置 PSS、首页滚动峰值 PSS、进出页面循环 N 次后 PSS 增量、后台驻留 PSS；每次构建对比 `mem.json`。

## 8. 常见坑

- **把 RSS 当单应用内存**：共享库/共享内存被重复计入；看 PSS，私有看 USS。
- **非 debug 应用强跑 `--mem-smaps`/`--mem-jsheap`**：失败不是内存没问题，换调试证书签名测试包。
- **漏掉多进程**：`ps -ef | grep <包名>` 可能不止一个进程；对每个进程分别采集，报告里标明 PID/进程名。
- **快照前没 GC**：把待回收垃圾当泄漏；先 `--gc` 再拍，且至少循环多轮。
- **进程重启后继续对比**：数据作废；记录 PID 变化。
- **把文件页缓存/按需加载当泄漏**：结合类别、回落情况与循环场景判断。
- **静态扫描结果当结论**：`scan_patterns.py` 只是入口清单。
- **快照含用户数据**：堆快照的字符串可能包含用户内容，报告/外发前脱敏，不上传公网。

## 9. 参考

- [hidumper 调试命令（华为开发者文档）](https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/hidumper)
- [ArkTS 内存泄漏故障模式概述](https://developer.huawei.com/consumer/cn/doc/doccenter-app-quality/bpta-overview-of-arkts-memory-leaks-overview)
- [JS 内存泄漏问题检测方法](https://developer.huawei.com/consumer/cn/doc/doccenter-app-quality/bpta-stability-js-memleak-detection)
- [使用 rawheap_translator 解析堆快照](https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/rawheap-translator)
- 指标与分类细节见 `references/memory-categories.md`；泄漏模式与优化清单见 `references/leak-playbook.md`。
