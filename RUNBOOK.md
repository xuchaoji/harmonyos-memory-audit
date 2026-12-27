# 照做版 RUNBOOK（给弱模型 / 人）

不想读完整 `SKILL.md` 时看这里。**照抄命令、按表判断、把失败如实写出来**，就能完成 80% 的内存分析。
`<包名>` 换成真实包名；不知道包名就看工程里 `AppScope/app.json5` 的 `bundleName`，或直接问用户。

```bash
S=~/.dsh/skills/harmonyos-memory-audit/scripts
```

## 0. 先记住 4 条

1. **先跑预检**，按输出里的“下一步”复制，不自己猜命令。
2. **只写实际采集到的数字**；没采到就写“未取得/未做运行时验证”，严禁编造。
3. 命令失败时看第 8 节“常见失败 → 下一步”，不要硬编结果。
4. 修复后必须用同条件复测（第 6 节），没复测就写“未验证”，不能说“已修复”。

## 1. 预检（30 秒）

统一入口：`python3 $S/audit.py --mode full --bundle <包名> --out <新目录>` 自动运行预检、快照和常驻建议；多进程改为 `--mode multi`。趋势、GC、堆导出需独立选择，不在默认流程自动执行。详见 README。

```bash
python3 $S/preflight.py --bundle <包名>
```

| 预检状态 | 含义 | 接下来 |
|---|---|---|
| `READY_FULL` | 设备在、应用在跑、debug 签名 | 走第 2 → 3 → 4 节 |
| `READY_PARTIAL` | 设备/进程在，但签名不是 debug 或未确认 | 走第 2 节，只能保证分类；不要声称能拿到堆快照 |
| `NO_DEVICE` / `NO_HDC` | 没有设备或没有 hdc | 走第 7 节（离线/静态），报告注明未做运行时验证 |
| `NO_PID` | 应用进程不在 | 让应用启动并停在目标页面，再重跑预检 |

## 2. 完整占用报告（必做）

检查 `mem.json` 中的 `summary.capture_status`：`FAILED` 或命令失败时停止对比，`PARTIAL` 时只分析可用项。缺失值 `null` 不代表 0。趋势分析至少需要 4 次有效采样；中断时 `analysis.status=INVALID_SEQUENCE`，重新采集，不沿用中断结论。

```bash
python3 $S/collect_mem.py --bundle <包名> --out /tmp/mem-before
# 多进程应用：预检会列出多个 PID，对每个 PID 各跑一次 --pid <pid>
```

产物：`/tmp/mem-before/report.md`、`mem.json`、`smaps_groups.csv`、`raw/`。

**读报告顺序（照着看）**

| 步骤 | 看哪里 | 回答什么 |
|---|---|---|
| 1 | 开头“进程/调试状态/明细来源” | 数据可不可信；是不是 debug 包 |
| 2 | 第 1 节 总览 | PSS 多少（核心）、RSS/USS、峰值 VmHWM |
| 3 | 第 2 节 官方分类 | ArkTS 堆 / native 堆 / GL+Graph+GPU+DMA / 文件页 各占多少 |
| 4 | 第 3 节 Top 清单 + 类别汇总 | 具体哪个 `.so`、哪个 `[anon:*]`/`[heap]`、哪个 ashmem 占了多少 |
| 5 | 第 3 节 `.so`/匿名/共享子表 + `smaps_groups.csv` | 完整清单；不要只看 Top 40 |

**交付时必须说到的 7 件事**（可照着 checklist 写）：

- [ ] 包名/PID/设备/时间/是否 debug/场景（如“冷启动静置 30s”）
- [ ] PSS/RSS/USS/峰值/线程数
- [ ] 官方分类表 + 占比
- [ ] Top 明细与“谁最占”（库/匿名区/共享缓冲），全量 CSV 路径
- [ ] 交叉校验（分类合计 vs 总 PSS；不一致要说明）
- [ ] 证据强弱、还缺什么（如“未取到堆快照”）
- [ ] 建议的下一步

示例输出见 `examples/sample_report_synthetic.md`（合成数据，只演示格式）。

## 2.5 常驻内存优化（不是判泄漏，但用户说“内存占用高”时必须做）

做完第 2 节后，先让顾问脚本把优化机会列出来：

```bash
# 基线（步骤 2 已生成 /tmp/mem-before/mem.json）
python3 $S/resident_advisor.py /tmp/mem-before/mem.json --out /tmp/resident-plan.md

# 有预算时加 --budget-mb <目标PSS MB>；有峰值快照时加 --peak /tmp/mem-peak/mem.json
python3 $S/resident_advisor.py /tmp/mem-before/mem.json --budget-mb <目标> \
  --peak /tmp/mem-peak/mem.json --out /tmp/resident-plan.md
```

然后照着 plan 做：

1. 打开 `/tmp/resident-plan.md`，只从 **P0/P1** 里挑 **1 项** 开始改，不要一次全改。
2. 按每项的“证据 → 动作 → 验证”来：动作没思路就抄 plan 里的动作；代码位置用 `scan_patterns.py` 找。
3. 改完后同条件复测：`collect_mem.py --out /tmp/mem-after` → `diff_mem.py` 对比；峰值场景用同样操作重采。
4. 验收：对应分类 PSS 下降、峰值不恶化、功能正常；**没有复测就写“未验证”**。
5. 把冷启动静置 30s PSS、首页峰值 PSS、页面循环增量、后台驻留 PSS 记入回归基线。

常见方向（plan 会自动挑）：延迟初始化/按需加载、缓存有界与淘汰、图片按尺寸解码、长列表 `LazyForEach`、页面销毁释放监听/定时器/Worker/Web、NAPI 引用配对、线程数控制。

不要做：清系统文件页缓存、删系统 `.so`、把文件页缓存当泄漏、没有预算却宣称“超标”。系统 `.so` 只作观测；只有确认属于应用自有的 `.so` 才考虑延迟加载/精简依赖。

## 3. 判泄漏（趋势观察）

```bash
python3 $S/leak_watch.py --bundle <包名> --samples 10 --interval 5 \
  --scenario "反复进出详情页 10 次" --out /tmp/leakwatch
```

采样期间让应用**反复做同一个操作**（能自动点就自动点，不能就请用户配合），结束后看 `/tmp/leakwatch/report.md`。

| 报告结果 | 怎么理解 | 下一步 |
|---|---|---|
| 写着“采样失败/进程已退出或重启” | 数据作废 | 重新启动应用，重新跑第 3 节 |
| `PSS 总量` + `ark ts heap` 疑似增长 | ArkTS 对象可能没释放 | 走第 5 节堆快照对比 |
| `native heap` 疑似增长 | C/C++/NAPI 泄漏 | 运行 `scan_patterns.py`，看 ASan/Native Allocation（第 4 节） |
| `GL/Graph/GPU` 疑似增长 | 图片/纹理/Web 未释放 | 查大图解码、`PixelMap.release()`、Web 生命周期 |
| `DMA/ashmem` 疑似增长 | 解码/相机/共享缓冲未释放 | 用 `--show-dmabuf` / `--show-ashmem` 对照 |
| `FilePage/.so/.db` 上升 | 多数是页缓存/代码映射 | 不要直接判泄漏；看是否会回落 |
| “未观察到明显单调增长” | 本轮未复现 | 增加循环次数/采样数，或做静置对照；不要断言“没有泄漏” |

> 只有“重复操作 + GC 后仍增长”的对象级证据才算强泄漏证据；单次高占比不是结论。

## 4. 找代码 + 修复

```bash
python3 $S/scan_patterns.py <工程目录> --min-severity medium --out /tmp/scan.md
```

- 先处理 `[HIGH]`，打开对应文件确认（句柄、事件和作用域配对只是启发式，清理可能在子函数/基类里）。
- 常见修法（照着改）：

```ts
// 1) 定时器
private timer: number = -1;
aboutToAppear() { this.timer = setInterval(() => this.refresh(), 1000); }
aboutToDisappear() { clearInterval(this.timer); }

// 2) emitter：保存同一回调引用
private onEvent = () => { /* ... */ };
aboutToAppear() { emitter.on('refresh', this.onEvent); }
aboutToDisappear() { emitter.off('refresh', this.onEvent); }

// 3) 图片来源：用完释放
const src = image.createImageSource(fd);
const pm = await src.createPixelMap({ desiredSize: { width: 200, height: 200 } });
// ... 使用 pm ...
pm.release(); src.release();

// 4) 长列表：ForEach -> LazyForEach + @Reusable；Worker 用完 terminate()
```

- C/C++：`napi_create_reference` 配 `napi_delete_reference`；`std::shared_ptr` 循环引用改 `weak_ptr`；
  `napi_create_threadsafe_function` 配 `napi_release_threadsafe_function`。
- 没把握的修复不要硬改；在报告里写清“候选位置 + 建议”，交给强模型/人 review。

## 5. ArkTS 堆快照（定位对象）

```bash
# 触发 GC 后拍基线
hdc shell hidumper --mem-jsheap <pid> --gc
hdc shell hidumper --mem-jsheap <pid>
# 操作目标场景 N 次
hdc shell hidumper --mem-jsheap <pid> --gc
hdc shell hidumper --mem-jsheap <pid>
# 取最新文件（在 /data/log/faultlog/temp）
hdc shell "ls -t /data/log/faultlog/temp | grep jsheap-<pid> | head"
hdc file recv /data/log/faultlog/temp/<file> ./after.heapsnapshot

python3 $S/analyze_heap.py before.heapsnapshot after.heapsnapshot --top 30 --out /tmp/heap-diff.md
```

- 快照文件可能不带扩展名；只要内容是 JSON 就按 `.heapsnapshot` 命名，`analyze_heap.py` 不挑扩展名。
- `.rawheap`：`rawheap_translator in.rawheap out.heapsnapshot` 后再分析（工具在 SDK `toolchains/` 或设备 `/bin/rawheap_translator`）。
- `analyze_heap.py` 只统计**自身大小**，大型快照可加 `--low-memory`；引用链/保留大小用 `python3 $S/heap_graph.py <快照> --target-id <对象ID>` 或 DevEco Profiler。
- 拿不到（非 debug 包/命令失败）：报告里写“未取得堆快照”，不要猜对象名。

## 6. 修复后复测（闭环）

```bash
python3 $S/collect_mem.py --bundle <包名> --out /tmp/mem-after
python3 $S/diff_mem.py /tmp/mem-before/mem.json /tmp/mem-after/mem.json --out /tmp/diff.md
python3 $S/leak_watch.py --bundle <包名> --samples 10 --interval 5 --out /tmp/leakwatch2
```

复测结果表直接抄进报告：

| 指标 | 修复前 | 修复后 | 变化 | 结论 |
|---|---:|---:|---:|---|
| PSS | ... | ... | ... | 是否下降 |
| 相关分类（如 ark ts heap） | ... | ... | ... | 是否对应下降 |
| 循环场景 PSS 增量 | ... | ... | ... | 是否不再单调增长 |
| 功能验证 | — | — | — | 页面/功能是否正常 |

**没复测就写“未验证”，不得写“已修复”。**

## 7. 没有设备 / 非 debug 包

```bash
# 离线分析别人保存的原始文件（hidumper_mem.txt、hidumper_smaps.txt、proc_smaps.txt、proc_status.txt、proc_smaps_rollup.txt）
python3 $S/collect_mem.py --offline <原始文件目录> --out /tmp/mem-offline

# 只有源码时：静态扫描 + 改代码
python3 $S/scan_patterns.py <工程目录> --min-severity medium
```

报告里必须写“未做运行时验证”；非 debug 包只能保证 `hidumper --mem` 分类，映射级/堆快照失败要如实说明。

## 8. 常见失败 → 下一步

| 看到的现象 | 原因 | 下一步 |
|---|---|---|
| `hdc list targets` 为空 / `[Empty]` | 没连设备、USB 调试未开、未授权 | 检查连接/授权；没设备就走第 7 节 |
| 预检 `NO_PID` | 应用没启动/包名错 | 启动应用；核对 `app.json5` 的 `bundleName`；或直接 `--pid` |
| `appProvisionType` 是 `release` | 非调试签名包 | 换调试证书签名测试包；否则只能拿分类 |
| `--mem-smaps` 没数据/报权限 | 非 debug 包或系统限制 | 用 `--mem` 分类；看 `/proc/<pid>/smaps` 是否有权限；否则说明“映射级不可用” |
| `--mem-jsheap` 没生成文件 | 非 debug 包、目录权限、命令参数 | 核对包签名；确认 `/data/log/faultlog/temp` 有 `jsheap-<pid>-*` 文件；报告写“未取得堆快照” |
| 输入是 `.rawheap` | 需要转换 | 用 `rawheap_translator` 转 `.heapsnapshot` |
| `leak_watch` 中途截断 | 进程退出/重启 | 该序列作废，重启应用后重跑 |
| 报告说“未观察到明显增长” | 可能场景未复现 | 增加循环/采样次数，做静置对照；不要断言无泄漏 |
| 修复后数值没降 | 改错位置/GC/缓存 | 看 `diff_mem.py` 分类与明细；重新触发 GC；不该继续改的停下交 review |
| 只有静态扫描命中 | 只是入口线索 | 必须用趋势或堆快照确认后再改 |

## 9. 什么时候交给强模型/人

- 需要读懂堆快照引用链、Dominator Tree、retained size（DevEco 界面操作）；
- 需要修改 NAPI/C++ 对象所有权、并发/线程安全相关修复；
- 多次采样结论矛盾，或需要业务语义判断（这个缓存该不该留）；
- 非 debug 包但必须拿映射级/对象级明细；
- 需要真机 UI 自动化来复现场景且当前没有手机联动。

## 10. 最终交付验收清单

- [ ] 采到了什么、来源命令是什么、还缺什么，写清楚
- [ ] 有总览（PSS/RSS/USS/峰值）和分类占比
- [ ] 有具体占用 Top 清单（库/匿名区/共享缓冲），含全量 CSV 路径
- [ ] 泄漏结论附证据（趋势/快照对比/引用链），不把“高”说成“泄漏”
- [ ] 修复建议对应证据与文件位置
- [ ] 修复后复测结果，或明确写“未验证”
- [ ] 没有把用户数据/堆快照外传
