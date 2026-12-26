> **合成样例**：由测试夹具生成的优化建议，仅演示格式与判断方式，不是真实应用数据。

# 常驻内存优化建议：com.example.demo

- 基线：采样 2026-12-26 14:04:56，PID 12345，设备 未知
- 数据来源：hidumper --mem-smaps；基线 PSS 48.9 MB
- 预算：40 MB → 基线 PSS 48.9 MB，超出预算 8.9 MB
- 生成时间：2026-12-26 14:27:17

> 本清单是“基于当前占用构成的候选优化项”，不是泄漏判定，也不保证每项都能带来收益；
> 每项都应先确认证据、一次只改一项、用同条件复测。

## 1. 基线概况

| 指标 | 数值 |
|---|---|
| PSS（核心） | 48.9 MB |
| RSS | 87.9 MB |
| USS（私有） | 39.1 MB |
| VmHWM（历史峰值 RSS） | 97.7 MB |

| 类别 | PSS | 占 PSS |
|---|---:|---:|
| native heap | 15.1 MB | 30.8% |
| ark ts heap | 12.4 MB | 25.3% |
| Graph | 8.0 MB | 16.4% |
| guard | 4.0 MB | 8.2% |
| .hap | 4.0 MB | 8.2% |
| .db | 2.0 MB | 4.1% |
| stack | 1.4 MB | 2.8% |
| AnonPage other | 1.1 MB | 2.2% |
| GL | 1.0 MB | 2.0% |

## 2. 谁最占（Top 5）

| # | 类别 | 名称/路径 | PSS | 占 PSS |
|---:|---|---|---:|---:|
| 1 | AnonPage native heap | [anon] | 15.0 MB | 30.8% |
| 2 | FilePage .so | /system/lib64/libark_jsruntime.so | 11.7 MB | 24.0% |
| 3 | AnonPage other | [anon:libc_malloc] | 6.8 MB | 14.0% |
| 4 | GL | [anon:GL texture] | 4.0 MB | 8.2% |
| 5 | AnonPage other | [anon:ArkTS Heap] | 2.0 MB | 4.1% |

## 3. 峰值场景对比

- 峰值快照：2026-12-26 14:04:56，PSS 48.9 MB；较基线 0 kB（+0.0%）

| 类别 | 基线 | 峰值 | 增量 |
|---|---:|---:|---:|
| GL | 1.0 MB | 1.0 MB | 0 kB |
| guard | 4.0 MB | 4.0 MB | 0 kB |
| stack | 1.4 MB | 1.4 MB | 0 kB |
| AnonPage other | 1.1 MB | 1.1 MB | 0 kB |
| .hap | 4.0 MB | 4.0 MB | 0 kB |
| native heap | 15.1 MB | 15.1 MB | 0 kB |
| Graph | 8.0 MB | 8.0 MB | 0 kB |
| ark ts heap | 12.4 MB | 12.4 MB | 0 kB |
| .db | 2.0 MB | 2.0 MB | 0 kB |

> 峰值增量可能是一次性缓存/按需加载；若同场景反复操作后仍持续上升，按 SKILL.md 流程 B 判泄漏。

## 4. 优化机会（按当前占比排序）

### [P0] Native 堆常驻压降

- **证据**：native heap 占进程 PSS 的 30.8%（15.1 MB）。 相关映射靠前：[anon] 15.0 MB；[anon:libc_malloc] 6.8 MB
- **动作（逐条确认，不要一次全改）**：
  - NAPI：napi_create_reference ↔ napi_delete_reference；napi_wrap 的 dispose 回调释放；threadsafe function 及时 release
  - C++ 容器/缓存设上限和淘汰；buffer 复用并释放；检查 shared_ptr 循环引用（改 weak_ptr）
  - 第三方 native SDK 延迟初始化、控制内部缓存上限；解码/媒体 session 用完释放
  - 用 scan_patterns.py 找 NAPI/资源配对候选，再用 ASan/LSan 或 DevEco Native Allocation 确认
- **验证**：同场景重测 native heap；对比 show-ashmem/show-dmabuf（若怀疑共享缓冲）

### [P0] ArkTS 堆常驻压降

- **证据**：ark ts heap 占进程 PSS 的 25.3%（12.4 MB）。
- **动作（逐条确认，不要一次全改）**：
  - 全局/静态缓存设上限与淘汰策略；不要持有 Context、页面组件实例、大 PixelMap
  - 检查页面销毁时是否清理定时器、emitter、订阅、监听；异步回调不要捕获整个页面
  - 长列表改 LazyForEach + @Reusable + 合理 cachedCount；图片解码用目标尺寸
  - AppStorage/PersistentStorage 只存轻量状态，不用的 key 及时 delete
  - 大 JSON/大字符串分块处理；页面 onPageHide/aboutToDisappear 释放页面级缓存
- **验证**：同场景重测 collect_mem.py；另用 analyze_heap.py 对比 GC 后基线/场景快照的对象类型变化

### [P1] 图形/显存类常驻压降

- **证据**：GL+Graph+GPU 占进程 PSS 的 18.4%（9.0 MB）。 GL 1.0 MB； Graph 8.0 MB；
- **动作（逐条确认，不要一次全改）**：
  - 图片按显示尺寸解码（desiredSize/缩略图），列表不要解码原图；用完释放 ImageSource/PixelMap
  - 控制图片/纹理缓存上限，复用纹理；避免频繁创建大纹理和大画布
  - Web 组件按需创建，页面销毁释放引用并清理缓存；不要全局持有 WebviewController
  - 用 hidumper --mem <pid> --show-gpumem 看详情（支持时）；反复进出页面后对比 GL/Graph 是否回落
- **验证**：同场景重测 collect_mem.py；对比 GL/Graph/GPU 分类与 smaps 中 GL/Graph 相关匿名区

### [P1] 首屏与冷启动常驻压降（延迟初始化 / 按需加载）

- **证据**：当前基线 PSS 48.9 MB。首屏常驻占比未单独测量，但这是最通用、风险最低的常驻内存优化入口。
- **动作（逐条确认，不要一次全改）**：
  - 梳理 Application/UIAbility 启动到首页出现前执行的初始化（SDK、缓存预热、预置数据、数据库/网络初始化）
  - 非首屏模块、第三方 SDK、大缓存改为进入对应页面时再初始化；首屏不用的对象不要在 Ability 启动时创建
  - 启动完成后释放首屏临时对象（首屏 JSON、预置数组、临时图片）
  - 用冷启动静置 30 秒的 PSS 作为优化前后对比基线；不要只看启动瞬间
- **验证**：冷启动后静置 30 秒，同设备同版本重跑 collect_mem.py，用 diff_mem.py 对比 PSS 与分类

## 5. 执行顺序与验收

1. 先把基线 `mem.json` 留档（冷启动静置 30 秒，同设备同版本）。
2. 从 P0 开始，一次只改一项（或一组强相关代码），记录改动。
3. 相同场景、相同操作序列重测：
   `python3 collect_mem.py --bundle <包名> --out /tmp/mem-after`
   `python3 diff_mem.py before/mem.json after/mem.json --out diff.md`
4. 达标口径：对应分类 PSS 下降、峰值不恶化、功能无回归；未复测写“未验证”。
5. 把结果写入回归基线：冷启动静置 PSS、首页峰值 PSS、页面循环增量、后台驻留 PSS。

## 6. 不要做的优化（常见误区）

- 不要为了降 PSS 去清系统文件页缓存、删系统库/框架库；`.so`/`.hap`/`.db`/FilePage 多为可回收页缓存或代码映射。
- 不要把“内存高”直接当泄漏；常驻优化和泄漏修复是两件事（先看占用构成，再看是否单调增长）。
- 不要在发布包开 ASan，不要把堆快照上传公网。
- 不要只凭一次前后采样就宣布优化有效；至少同场景复测一次，最好加一组静置对照。
