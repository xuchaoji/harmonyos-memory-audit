# 鸿蒙内存指标与分类口径

## 1. 四个核心指标

| 指标 | 定义 | 用来看什么 | 注意 |
|---|---|---|---|
| PSS | 私有内存 + 共享内存按共享它的进程数均摊 | **单应用实际占用**、系统统计口径、分类占比 | 最适合做常驻/泄漏的主指标 |
| RSS | 已驻留物理内存 = shared_clean + shared_dirty + private_clean + private_dirty | 物理占用、历史峰值（VmHWM） | 共享库/共享内存会被多个进程重复计入，不能直接当单应用成本 |
| USS | 仅进程私有内存（≈ Private_Clean + Private_Dirty） | “只有这个进程在用”的部分、泄漏增量 | 有些页是共享的，泄漏不一定只体现在 USS |
| VSS | 虚拟地址空间大小（VmSize） | 看地址空间布局/是否异常映射 | 包含未分配物理页的虚拟区，不能用来衡量真实压力 |
| SwapPSS | 被换出到 swap/zram 的页面按比例分摊 | 低内存时应用被换出的量 | 高不代表泄漏；要看是否持续增长 |

VMA 大小单位在 `/proc/<pid>/smaps` 和 `hidumper` 中都是 **kB**。
`RSS = Shared_Clean + Shared_Dirty + Private_Clean + Private_Dirty`。

## 2. hidumper --mem <pid> 的列

官方输出（API 版本不同会略有差异，以实际输出为准）：

```
Pss Total | Shared Clean | Shared Dirty | Private Clean | Private Dirty |
Swap Total | SwapPss Total | Heap Size | Heap Alloc | Heap Free
```

- 每一行是一个内存类别；`native heap:` 后面的 `jemalloc meta` / `jemalloc heap` / `brk heap` / `musl heap` 是子项，**求和时不能重复计入** native heap 总量。
- `Heap Size/Alloc/Free` 只对堆类类别有意义。
- `hidumper --mem <pid>` 的数据来源是 `/proc/<pid>/smaps`，**包含图形内存**；`hidebug.getAppNativeMemInfo()` 等接口来源是 `smaps_rollup`，**不含图形内存**，两者有差异是正常的（官方文档有专门说明）。
- `hidumper --mem`（无 pid）给整机各进程列表，可用于确认目标进程与系统总体压力，不用于单应用归因。

### 常见类别与含义

| 类别 | 含义 | 常见组成/排查方向 |
|---|---|---|
| GL | OpenGL ES 图形资源 | 纹理、FBO、shader；大图/多 Web 组件/未 release 的纹理 |
| Graph | 渲染引擎图形内存（RS/Skia 等） | 图形缓冲、图片解码缓存、绘制缓存 |
| GPU | GPU 显存 | GPU 资源；配合 `--show-gpumem` |
| DMA / Dma | DMA/ION 缓冲区 | 编解码、相机、硬件 buffer；配合 `--show-dmabuf` 查 `buf_name` |
| ark ts heap | ArkTS（JS）堆对象 | 业务对象、数组、字符串、闭包、Context、页面组件；对象级看堆快照 |
| native heap | C/C++ 堆 | jemalloc/musl/brk；NAPI、解码、三方 native SDK |
| .hap | 应用包映射 | 包内资源映射，通常稳定 |
| stack | 线程栈 | 线程/Worker 数量；异常高时查线程创建 |
| AnonPage other | 未归类匿名页 | `[anon:*]`、`[heap]`、共享缓冲等；看 smaps 明细 |
| FilePage other / .so / .db / .ttf | 文件页缓存/代码/数据库/字体 | 通常是可回收缓存或代码映射，不优先当泄漏 |
| dev | 设备/内核映射 | `/dev/*`、`[vdso]` 等 |
| guard | 保护页 | 预留/保护页，通常较小 |
| Ashmem | 共享内存 | 跨进程共享 buffer、相机/解码缓冲；`--show-ashmem` |
| Purgeable | 可回收内存 | `PurgSum`/`PurgPin`；可被系统回收 |

## 3. smaps 明细口径

`hidumper --mem-smaps <pid>`（官方聚合，同段合并，带 Counts）列：

```
Size Rss Pss Shared Clean Shared Dirty Private Clean Private Dirty Swap SwapPss [Counts] Category Name
```

- 源码：先尝试 `hidumper --mem-smaps <pid>`；失败时用 `hidumper --mem-smaps <pid> -v`；再不行读 `/proc/<pid>/smaps` 自行聚合（`collect_mem.py` 已实现）。
- `--mem-smaps` 需要**调试证书签名的 debug 应用**；核对命令：
  `hdc shell "bm dump -n <包名> | grep appProvisionType"` → 期望 `"appProvisionType": "debug"`。
- 原始 `/proc/<pid>/smaps` 字段：
  - `Size` 虚拟大小；`Rss` 驻留；`Pss` 分摊驻留；`Shared_Clean/Dirty`、`Private_Clean/Dirty`；`Swap`、`SwapPss`；`Anonymous`。
  - 没有 `Counts`；`collect_mem.py` 按 `(category, 映射路径)` 聚合并计数。
- 映射归类：`.so`（按库路径）、`.hap`、`.abc`、字体、数据库、`/dev/ashmem/*`、DMA/GPU 设备节点、`[anon:*]`（按 tag 分组，如 `[anon:ArkTS Heap]`、`[anon:libc_malloc]`）、`[heap]`、`[stack]`、空路径匿名页。
- 已知限制：
  - 只能定位到“库/映射/匿名区 tag”，**无法直接区分 ArkTS 堆里的具体对象**；对象级必须用堆快照/DevEco Profiler。
  - 同一 so 文件可能被多个进程共享，PSS 已按共享进程数分摊；不同时间点采样 PSS 会有抖动。
  - 非 debug 包或无权限时 smaps 不可读；只能退回 `hidumper --mem` 分类。

## 4. 堆快照口径

- ArkTS 堆快照是标准 heapsnapshot 格式（V8 兼容），元信息在 `snapshot.meta`：
  - `node_fields`：`type, name, id, self_size, edge_count, trace_node_id, detachedness`
  - `self_size` 是**对象自身大小**，不含其引用对象。
  - `retained size`（保留大小，对象不可达后能释放的总大小）与引用链（Retainers）需要 DevEco Profiler / `devecocli profiler mem-analyzer jsleak` 等工具计算。
- `analyze_heap.py` 的聚合：
  - `type` 用 `node_types[0]` 映射（如 `object`、`string`、`array`、`closure`）；
  - `name` 取 `strings[name]`；`string` 类型固定聚合为 `<string>`；
  - 按 `(type, name)` 汇总数量与 self size；
  - 对比模式按同一 key 求前后差值，按增长大小排序。
- 采样前置：先 `hidumper --mem-jsheap <pid> --gc` 触发 GC，再导出快照；循环操作多轮后再 GC + 快照，避免把临时垃圾当泄漏。
- 进程级/线程级：`hidumper --mem-jsheap <pid>` 导出各 JS 线程快照；`-T <tid>` 指定线程；DevEco Profiler 可导进程级快照（更完整）。SharedHeap（Sendable 对象）信息可能在线程级快照中不完整，泄漏严重时以进程级/DevEco 为准。
- 格式：默认 heapsnapshot JSON；`--raw` 生成 `.rawheap` 二进制；OOM 自动生成的 rawheap 路径以设备实际为准（常见于 `/data/log/reliability/resource_leak/`、faultlog 相关目录）。用 `rawheap_translator [rawheap] [heapsnapshot]` 转换。

## 5. 数字核对与误差

1. `hidumper --mem` 分类合计（只算主行）应 ≈ `smaps_rollup` 的 PSS / 明细 PSS 合计；若差 > max(1 MB, 5%)，报告里会提示，需检查采样时刻、权限、是否漏了多进程。
2. `--mem-smaps` 与 `/proc/<pid>/smaps` 聚合结果可能略不同（分组方式/时刻/是否含某些映射），以两者的“类别合计”交叉校验，不要求逐行一致。
3. `hidumper --mem` 与 `hidebug` 接口差异：hidumper 来自 `/proc/pid/smaps`（含图形内存），hidebug 的 `getAppNativeMemInfo` 类接口来自 `smaps_rollup`（不含图形内存）；比较时用同一口径。
4. 采样操作会改变内存：每次采集前后不要插入新的页面跳转/后台加载；循环泄漏测试时每轮操作尽量一致。
5. 数据单位：脚本统一按 **kB** 存储和计算，展示时自动换算 MB/GB。
