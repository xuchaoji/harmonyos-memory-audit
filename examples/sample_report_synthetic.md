> **合成样例**：以下内容由测试夹具（假设备/假数据）生成，仅用于演示报告格式，不是真实应用数据。

# 鸿蒙应用内存占用报告：com.example.demo

- 采样时间：2026-12-26 14:08:23
- 进程：PID 12345，包名 com.example.demo，设备 fake-serial
- 调试状态：appProvisionType = debug；线程 42；fd 100
- 明细来源：hidumper --mem-smaps；hidumper 分类合计 PSS 48.9 MB

> 包名 com.example.demo 对应多个进程 [12345, 12346]，本次分析 PID 12345；多进程应用请对每个进程分别运行（--pid）。

## 1. 总览

| 指标 | 数值 |
|---|---|
| PSS（实际分摊占用，核心指标） | 48.9 MB（50,072 kB） |
| RSS（驻留物理内存） | 87.9 MB（90,000 kB） |
| USS（进程私有） | 39.1 MB（40,000 kB） |
| SwapPSS | 1.0 MB（1,024 kB） |
| VmSize（虚拟地址空间） | 1.1 GB（1,200,000 kB） |
| VmRSS（/proc/status） | 87.9 MB（90,000 kB） |
| VmHWM（历史峰值 RSS） | 97.7 MB（100,000 kB） |
| VmSwap | 2.0 MB（2,048 kB） |
| Threads | 42 |

smaps_rollup 细分：Pss_Anon=34.2 MB；Pss_File=14.6 MB；Pss_Shmem=72 kB

## 2. 官方分类占用（hidumper --mem）

| 类别 | PSS | 占进程 PSS | RSS（推算） | 私有 | 共享 | SwapPSS | Heap Alloc / Size | 说明 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| GL | 1.0 MB | 2.0% | 1.0 MB | 1.0 MB | 0 kB | 0 kB | 0 kB / 0 kB | OpenGL ES 纹理/缓冲等 |
| Graph | 8.0 MB | 16.4% | 8.5 MB | 6.0 MB | 2.5 MB | 0 kB | 0 kB / 0 kB | 渲染引擎图形内存（RS/Skia 等） |
| ark ts heap | 12.4 MB | 25.3% | 17.6 MB | 12.2 MB | 5.4 MB | 3.0 MB | 0 kB / 0 kB | ArkTS（JS）堆对象，方舟虚拟机管理 |
| guard | 4.0 MB | 8.2% | 0 kB | 0 kB | 0 kB | 0 kB | 0 kB / 0 kB | 保护页/预留页 |
| native heap | 15.1 MB | 30.8% | 40.6 MB | 14.1 MB | 26.5 MB | 18.3 MB | 52.3 MB / 54.5 MB | C/C++ 堆（jemalloc / musl / brk） |
| .hap | 4.0 MB | 8.2% | 4.0 MB | 4.0 MB | 0 kB | 0 kB | 0 kB / 0 kB | 应用包映射 |
| AnonPage other | 1.1 MB | 2.2% | 5.8 MB | 968 kB | 4.8 MB | 4.2 MB | 0 kB / 0 kB | 未归类匿名页（含堆、线程栈、驱动/共享缓冲等） |
| stack | 1.4 MB | 2.8% | 1.4 MB | 1.4 MB | 0 kB | 28 kB | 0 kB / 0 kB | 线程栈 |
| .db | 2.0 MB | 4.1% | 2.0 MB | 2.0 MB | 0 kB | 0 kB | 0 kB / 0 kB | 数据库文件页缓存 |

native heap 子项：

| 子项 | PSS | 占进程 PSS |
|---|---:|---:|
| jemalloc meta | 1,010 kB | 2.0% |
| jemalloc heap | 12.8 MB | 26.2% |
| brk heap | 1.2 MB | 2.5% |
| musl heap | 32 kB | 0.1% |

## 3. 具体占用清单（映射/库/匿名区级）

数据来源：hidumper --mem-smaps。按 PSS 降序；PSS 是共享内存分摊后的值，最接近系统统计口径。

### 3.1 按类别汇总

| 类别 | 项数 | PSS | 占进程 PSS | RSS | USS（私有） |
|---|---:|---:|---:|---:|---:|
| AnonPage native heap | 1 | 15.0 MB | 30.8% | 19.5 MB | 13.7 MB |
| FilePage .so | 1 | 11.7 MB | 24.0% | 29.3 MB | 10.7 MB |
| AnonPage other | 2 | 8.8 MB | 18.1% | 12.1 MB | 8.2 MB |
| GL | 1 | 4.0 MB | 8.2% | 4.0 MB | 4.0 MB |
| stack | 1 | 1.0 MB | 2.0% | 1.0 MB | 1.0 MB |
| FilePage other | 1 | 0 kB | 0.0% | 0 kB | 0 kB |

### 3.2 Top 7 具体占用

| # | 类别 | 名称/路径 | 映射数 | PSS | 占进程 PSS | RSS | USS | SwapPSS |
|---:|---|---|---:|---:|---:|---:|---:|---:|
| 1 | AnonPage native heap | [anon] | 1 | 15.0 MB | 30.8% | 19.5 MB | 13.7 MB | 0 kB |
| 2 | FilePage .so | /system/lib64/libark_jsruntime.so | 1 | 11.7 MB | 24.0% | 29.3 MB | 10.7 MB | 0 kB |
| 3 | AnonPage other | [anon:libc_malloc] | 2 | 6.8 MB | 14.0% | 8.1 MB | 6.2 MB | 0 kB |
| 4 | GL | [anon:GL texture] | 1 | 4.0 MB | 8.2% | 4.0 MB | 4.0 MB | 0 kB |
| 5 | AnonPage other | [anon:ArkTS Heap] | 1 | 2.0 MB | 4.1% | 4.0 MB | 2.0 MB | 0 kB |
| 6 | stack | [stack] | 1 | 1.0 MB | 2.0% | 1.0 MB | 1.0 MB | 0 kB |
| 7 | FilePage other | [anon] | 3 | 0 kB | 0.0% | 0 kB | 0 kB | 4 kB |

*共 7 个分组；完整清单见同目录 smaps_groups.csv 与 mem.json。*

### 3.3 动态库（.so）占用

| 名称 | 映射数 | PSS | 占进程 PSS | USS |
|---|---:|---:|---:|---:|
| /system/lib64/libark_jsruntime.so | 1 | 11.7 MB | 24.0% | 10.7 MB |

### 3.4 匿名内存细分

| 名称 | 映射数 | PSS | 占进程 PSS | USS |
|---|---:|---:|---:|---:|
| [anon] | 1 | 15.0 MB | 30.8% | 13.7 MB |
| [anon:libc_malloc] | 2 | 6.8 MB | 14.0% | 6.2 MB |
| [anon:ArkTS Heap] | 1 | 2.0 MB | 4.1% | 2.0 MB |

## 5. 自动诊断线索

- native heap 约 30.8%（15.0 MB），重点查 C/C++ 分配、NAPI 引用（napi_create_reference 是否配对释放）、解码缓冲区与第三方 native SDK。
- 未归类匿名页约 48.8%（23.9 MB），看第 3 节 [anon:...]/[heap] 对应映射，常见为 libc malloc、线程栈、共享缓冲。
- 以上仅基于单次快照的分类占比，不等于泄漏结论。常驻优化与泄漏判定见 SKILL.md 的流程 B/C/D。

## 6. 下一步

- 看具体对象：ArkTS 堆快照 → `scripts/analyze_heap.py`；Native 泄漏 → ASan/LSan 或 Native Allocation。
- 判泄漏：`scripts/leak_watch.py --bundle <包名> --samples 10 --interval 5`（期间反复操作目标场景）。
- 交叉校验：对比修复前后两份 mem.json 的同类别数值与 smaps_groups.csv。
