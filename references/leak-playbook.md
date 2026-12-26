# 鸿蒙内存泄漏模式、优化与回归手册

## 1. 泄漏的判定标准（避免误报）

- **泄漏**：同一操作循环 N 次（建议 ≥10 次，且操作间有足够时间/GC），进程内存或某一分类在 GC 后仍单调增长，或堆快照里某构造器对象数量持续增加。
- **不是泄漏**：
  - 首次进入页面按需加载/缓存的一次性上升；
  - 文件页缓存 `.so/.hap/.db/FilePage other` 上升（可回收）；
  - 短时 GC 尚未回收（快照前先 `--mem-jsheap <pid> --gc`）；
  - 进程重启后的测量（数据作废）；
  - 系统压力下的 Swap 波动。
- 证据链优先级：循环趋势 → GC 后堆快照对比 → 引用链/分配栈 → 源码位置。
- 静态扫描、单次高占比只能作为“入口线索”。

## 2. ArkTS 常见泄漏模式

| 模式 | 典型现象 | 修复 |
|---|---|---|
| 定时器未清 | `setInterval/setTimeout` 在 `aboutToDisappear` 未清理，回调捕获 this/Context | 结束时 `clearInterval/clearTimeout`；确保 `aboutToDisappear` 与异常路径都清理 |
| 事件未注销 | `emitter.on` 没有 `emitter.off`，匿名回调无法移除 | 保存回调引用并 `off(id)`；或用 `offAll`（确认不影响其他订阅者） |
| 监听未移除 | addEventListener/系统订阅未 remove | 注册与注销成对；异步创建之后若页面已销毁要立即清理 |
| 全局/静态缓存 | `globalThis.x = ...`、模块级 Map/数组、单例持页面/Context/PixelMap | 缓存设上限 + LRU/淘汰；不放 Context/组件实例；页面隐藏或退出时释放 |
| 闭包捕获 | 回调/异步任务引用大对象、长生命周期委托 | 只捕获必要字段；任务取消后解除引用；避免异步回调里持有整个页面 |
| 页面组件常驻 | `ForEach` 一次渲染超长列表；`@Reusable` 未用 | `LazyForEach` + `@Reusable` + 合理 `cachedCount`；长列表数据分页 |
| 图片/像素缓存 | `ImageSource.createPixelMap` 结果长期缓存；未调 `release()` | 目标尺寸解码（desiredSize/缩略图）；用完 `release()`；缓存有上限 |
| Web 组件 | 多个 Web 实例常驻、`WebviewController` 被全局持有 | 按需创建，页面销毁释放引用，清理缓存/历史 |
| Worker/Task | `new Worker` 后不 `terminate`；Worker 内含大对象 | 任务结束 `terminate`；优先 `TaskPool` 并控制任务生命周期 |
| jsLeakWatcher | 需要更精准的 JS 对象泄漏 | 应用内 `jsLeakWatcher.enable` + `watch`，再 `hidumper --mem-jsheap <pid> --leakobj` 导出 leaklist；配合 DevEco 导入 |
| AppStorage | 大对象写入全局存储、无删除 | 只存轻量状态；页面退出 `delete` 或改页面级状态 |

## 3. Native 常见泄漏模式

| 模式 | 排查 | 修复 |
|---|---|---|
| `napi_create_reference` 未配 `napi_delete_reference` | `scan_patterns.py`、ASan/LSan、Native Allocation | 在对象销毁/dispose 回调/模块卸载时删除引用；引用计数配对 |
| `napi_wrap` 的 finalize 缺失 | 同上 | 最后一个参数传 finalize 并释放 native 资源 |
| thread-safe function 未 release | 扫描 + 代码审查 | 工作线程退出前 `napi_release_threadsafe_function`；防止回调常驻 |
| C++ 容器只增不减 | `std::vector/map/list` 缓存无淘汰 | 上限/定期清理；对象池设上限 |
| `shared_ptr` 循环引用 | 代码审查、ASan 不报但对象不析构 | 一方改 `weak_ptr` |
| 线程/句柄未释放 | 线程数增长、fd 增长 | join/detach 与生命周期管理；关闭 fd |
| 第三方 native SDK | Native Allocation 栈、库名 | 核对初始化/释放 API；升级或控制缓存 |
| ASan 使用 | CMake 加 `-fsanitize=address -fno-omit-frame-pointer`（compile+link，exe/shared 都要） | debug 包复现，看 hilog 的 ASan/LSan 报告；只用于排查，不开进发布包 |

## 4. 图形 / 共享缓冲

- `GL`/`Graph`/`GPU` 增长：先用 `--show-gpumem` 看详情；检查大图解码尺寸、纹理复用、页面销毁后的 PixelMap/ImageSource release、Web 组件复用。
- `DMA`：`hidumper --mem <pid> --show-dmabuf` 输出带 `buf_name`/`size`，对前后快照按 buffer 名称比对，定位未释放的解码/相机缓冲。
- `Ashmem`：`--show-ashmem` 看 ashmem 名称、大小；结合 smaps 的 `/dev/ashmem/<name>` 行。
- 注意 `hidumper --mem` 含图形内存，而 `hidebug` 部分接口不含；对比时标注口径。

## 5. 常驻内存优化清单

先用 `resident_advisor.py <mem.json> --out plan.md` 按你应用的实际占用生成 P0/P1 候选（证据→动作→验证），
再按下表逐项实施；每轮只改一项，用 `diff_mem.py` 同条件复测。

按收益/风险排序建议：

1. **首屏延迟初始化**：非首屏业务模块、SDK、大缓存按需加载；启动时只做必需初始化。
2. **图片按尺寸解码**：列表/缩略图用目标尺寸；解码后尽快 `release()`；不要全量预加载。
3. **列表虚拟化**：`LazyForEach` + `@Reusable` + 合理 `cachedCount`，避免 `ForEach` 全量渲染。
4. **生命周期清理**：`aboutToDisappear`/`onPageHide` 清理定时器、监听、订阅、缓存、Worker、Web，注意异步创建完成后页面已销毁的情况。
5. **缓存有界**：内存缓存/全局状态设置上限与淘汰；不把 Context、组件、大 PixelMap 放进全局。
6. **大对象处理**：大 JSON/字符串分块/流式；避免一次性构建大数组和大字符串拼接。
7. **后台任务**：控制并发与常驻 Worker；用 TaskPool 并设生命周期/超时。
8. **共享缓冲/解码**：解码/相机/播放器会话用完关闭，buffer 及时释放。
9. **回归门禁**：把冷启动静置 PSS、滚动峰值、页面循环增量、后台驻留写进构建自检。

## 6. 回归基线模板

记录格式（`mem.json` 便于程序对比）：

| 指标 | 基线 | 修复后 | 变化 | 条件 |
|---|---|---|---|---|
| 冷启动静置 30s PSS | ... kB | ... kB | ... | 同设备/版本/账号 |
| 首页滚动峰值 PSS | ... kB | ... kB | ... | 同滚动脚本 |
| 进出页面 N 次后 PSS 增量 | ... kB | ... kB | ... | N=20，GC 后 |
| ark ts heap | ... kB | ... kB | ... | `hidumper --mem` |
| native heap | ... kB | ... kB | ... | `hidumper --mem` |
| GL/Graph/GPU | ... kB | ... kB | ... | `hidumper --mem` |
| 堆快照增长 Top 对象 | ... | ... | ... | GC 后快照对比 |

阈值由项目自定；建议至少满足：循环场景 PSS 增量不随轮次线性增长、修复项对应分类下降、无新增异常分类。

## 7. 常用命令速查

```bash
# 设备/应用
hdc list targets
hdc shell "ps -ef | grep <包名>"
hdc shell "bm dump -n <包名> | grep appProvisionType"   # 需 "debug"

# 采集与报告
python3 scripts/collect_mem.py --bundle <包名> --out <dir>
python3 scripts/collect_mem.py --pid <pid> --out <dir> --jsheap
python3 scripts/collect_mem.py --offline <rawDir> --out <dir>

# 原始命令
hdc shell hidumper --mem <pid>
hdc shell hidumper --mem-smaps <pid>          # debug 应用
hdc shell hidumper --mem <pid> --show-ashmem
hdc shell hidumper --mem <pid> --show-dmabuf
hdc shell hidumper --mem <pid> --show-gpumem
hdc shell hidumper --mem <pid> --show-arktsheap
hdc shell "cat /proc/<pid>/smaps_rollup"
hdc shell "cat /proc/<pid>/status"

# ArkTS 堆快照（debug 应用；输出在 /data/log/faultlog/temp）
hdc shell hidumper --mem-jsheap <pid> --gc
hdc shell hidumper --mem-jsheap <pid>              # heapsnapshot
hdc shell hidumper --mem-jsheap <pid> --raw        # .rawheap
hdc shell hidumper --mem-jsheap <pid> --leakobj    # 需 jsLeakWatcher
hdc shell "ls -t /data/log/faultlog/temp | grep jsheap-<pid>"
hdc file recv /data/log/faultlog/temp/<file> ./x.heapsnapshot

# 分析
python3 scripts/analyze_heap.py x.heapsnapshot
python3 scripts/analyze_heap.py before.heapsnapshot after.heapsnapshot
python3 scripts/leak_watch.py --bundle <包名> --samples 10 --interval 5
python3 scripts/scan_patterns.py <工程目录> --min-severity medium
```
