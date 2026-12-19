# 基于 LLVM BOLT 的 L1I 与 DSB 缓存组冲突感知函数布局与着色优化设计文档

> **项目名称**：LLVM BOLT L1I/DSB Cache-Set Conflict-Aware Function Placement & Coloring (`--icache-set-coloring`)  
> **代码基线**：LLVM Project Mainline `d7d073ce6c465a4260261006fe09275853c19b62`（2026-12-19，LLVM 24.0.0git）  
> **实验平台**：2× Intel Xeon Platinum 8380（Ice Lake-SP / Sunny Cove，2.30 GHz，80 核 160 线程，251 GiB RAM，Ubuntu 22.04.5，Linux 6.8，物理机 LBR + 100.0% 零复用 6 事件硬件 PMU）  
> **交付物清单**：纯净补丁 [bolt-icache-set-coloring.patch](./patch/bolt-icache-set-coloring.patch)（严格收敛于 `bolt/` 内 13 个文件，+1695/-1 行）、全 8 负载一键复现 Docker 镜像（`bolt-icache-coloring:latest`，Image ID `68244ce11fb6`，339 MiB，已发布于 [GitHub Release v1.0](https://github.com/Zephyr-777/bolt-icache-coloring/releases/tag/v1.0)，SHA-256 `296eef1326102478f24c3575bc2ffcc039e3630b3a18f757566bfece930d97d8`）、完整原始实验数据、ELF 机器码一致性核验报告与 SVG 图表。

---

## 1. 问题描述

### 1.1 背景与主线 LLVM BOLT 的核心盲区

LLVM BOLT 是基于运行期 Profile 的后链接二进制优化器（Post-Link Optimizer），在 ELF 重定位模式下重构函数控制流图（CFG），依据硬件 LBR 或插桩 Profile 重排基本块与函数，从而改善大型应用的指令前端局部性。

在主线 LLVM BOLT（`d7d073ce6c46`）中，代码布局由两级优化组成：

1. **函数内基本块重排**：`ExtTSPReorderAlgorithm`（`bolt/lib/Passes/ReorderAlgorithm.cpp` 调用 `llvm/lib/Transforms/Utils/CodeLayout.cpp`），通过最大化顺序落空（fall-through）与短距前向/后向跳转权重来提升指令空间局部性。
2. **函数间重排**：`ReorderFunctions`（`bolt/lib/Passes/ReorderFunctions.cpp`）提供 `hfsort` 与 `cdsort`（Cache-Directed Sort）。

审计主线 `cdsort` 实现可知，其簇合并收益函数仅包含两项：

$$\Delta \text{Score} = \Delta \text{DistLocality} + \lambda_{\text{freq}} \cdot \Delta \text{FreqLocality}$$

其中：
- `distBasedLocalityGain` 仅建模调用者与被调用者之间的一维线性字节距离；
- `freqBasedLocalityGain` 仅建模**全相联 4 KiB i-TLB 页缺失概率**；
- 内置指标输出 `CacheMetrics::printAll()`（`bolt/lib/Passes/CacheMetrics.cpp`）也仅输出 i-TLB 预期命中率与基本块 TSP 得分，**缺乏 L1I 与 DSB 组相联冲突诊断**（且在未启用 `-g` / `--enable-bat` 时因 `BinaryFunction::requiresAddressMap()` 未包含 `opts::PrintCacheMetrics`，会导致 `--print-cache-metrics` 缺失基本块输出地址映射）。

**核心问题**：主线 BOLT 将指令前端抽象为“全相联 + 一维字节距离”，对现代 x86-64 处理器两级组相联前端（L1I 指令缓存与 DSB 微操作缓存）的**组索引周期冲突（Set-Associative Conflict Misses）**与 **64 B 解码窗口对齐敏感性**不可见。

### 1.2 现代 x86-64 两级组相联指令前端冲突机理

以实机平台 **Intel Xeon Platinum 8380（Ice Lake-SP / Sunny Cove）** 为例，其两级组相联指令前端规格如下：

| 前端硬件结构 | 总容量 / 规格 | 行 / 窗口大小 $L$ | 组数 $S$ | 硬件相联度 $W$ | 组索引周期 $P = S \times L$ | 冲突模型阈值与微架构现象 |
|---|---|---:|---:|---:|---:|---|
| **L1I 指令缓存** | 32 KiB | 64 B | **64 组** | 8 路 | **4096 B (4 KiB)** | 同组有效竞争 64 B 行数 $W_{\text{eff}} > 8$ 时诱发 L1I 冲突驱逐 |
| **DSB（Decoded Stream Buffer / µop Cache）** | 2.25K µops | 64 B 窗口 | **32 组** | 8 路（单 64 B 窗口最多占 3 路、每路至多 6 µops） | **2048 B (2 KiB)** | 密集 x86 代码单行可占用 2–3 路 DSB；本设计采用 $W_{\text{DSB}}^{\text{eff}} = \max(1, \lfloor W_{\text{DSB}}/2 \rfloor) = 4$ 作为经验代理阈值，超过后更易发生 DSB 驱逐与高代价 DSB→MITE 切换 |

在默认主线 BOLT 配置（`--relocs --reorder-blocks=ext-tsp --reorder-functions=cdsort --split-functions --split-all-cold`）下，存在三类典型前端冲突场景：

1. **周期步长热入口堆叠（2 KiB / 4 KiB 模别名）**：当多个高频函数包含高频快路径与非零低频温路径（`--split-all-cold` 仅切分零频块，温路径仍留在主热段）导致函数间距接近 2 KiB 或 4 KiB 整数倍时，默认 64 B 对齐反而会把全部热快路径强行对齐到同一 L1I/DSB 组。在实机 `bench_vm_dispatch` 上，主线 `bolt-default` 反而相对未优化 `no-bolt` **倒退了 `-7.10%` cycles**（L1I MPKI 从 `49.21` 恶化至 `60.92`，MITE uops 从 `2405.4M` 增至 `2699.4M`，DSB 交付微操作占比 `dsb_share_pct` 从 `40.31%` 跌至 `31.33%`）。
2. **2 KiB DSB 周期冲突**：即使在 4 KiB L1I 周期上错开或仅轻度过载，相隔 2 KiB 的热函数仍会落入同一 DSB 组，导致大量微操作回退至传统解码管线（`idq.mite_uops` 升高）。
3. **跨页局部性破坏与 64 B 解码窗口失齐风险**：若着色重排破坏 4 KiB 页内局部性或将 `AlignerPass` 对齐到 64 B 边界的热函数推离边界，反而可能增加 i-TLB 缺失或 MITE 交付量。

与此同时，不同程序的指令前端瓶颈差异巨大：未优化 `clang-24` 编译 `sqlite3.c` 的用户态 L1I 缺失高达 **37.67 MPKI**（DSB 交付占比仅 **50.04%**），但热代码跨度高达 **3.85 MiB（4,041,919 B）**，以容量缺失为主；而压缩内核 `zstd` 的 L1I 缺失仅 **0.29 MPKI**、DSB 交付占比 **99.14%**，几乎无冲突空间。

### 1.3 有效负载与无效负载边界

| 负载类别 | 程序与微架构特征 | 预期与实测效果 | 门控与安全策略 |
|---|---|---|---|
| **有效负载 A：周期步长冲突型**（`bench_vm_dispatch`、`bench_pipeline_conflict`） | 热工作集 40–100 KiB（超过 2 KiB/4 KiB 周期），活跃快路径可装入 L1I/DSB，但存在严重 2 KiB/4 KiB 组别名冲突 | **显著统计收益**：`bench_vm_dispatch` 相对 BOLT 默认 **`+29.36%`** cycles（L1I `-83.7%`、MITE `-86.4%`）；`bench_pipeline_conflict` **`+2.11%`** cycles（MITE `-57.7%`） | 64 B 整数倍预算着色填充（$\le 3\%$ 热段膨胀） |
| **边界负载 B：中等热工作集解释器/数据库**（`Lua 5.4`、`SQLite3`） | 热代码 24–37 KiB，L1I 远未过载（MPKI `0.06–0.07`），仅 DSB 局部轻度过载或低于冲突强度阈值 | **温和改善或安全跳过**：`Lua` 减少 MITE `-6.3%`（cycles 点估计 `+1.46%`，95% CI 跨零未达统计显著）；`SQLite3` 因冲突强度 `0.00006 < 0.001` 自动跳过（**0 B 改动**） | Gate 2b（0.1% 冲突强度阈值）+ 64 B 对齐与页不变式保护 |
| **边界负载 C：超大工作集前端受限应用**（`Clang-24`，228 MiB） | 热段跨度 **3.85 MiB**（L1I 容量的 ~120 倍），**容量缺失主导**且静态聚合 Profile 混叠多个非同时执行阶段 | **微弱持平 / 满足非劣效**：cycles **`+0.04%`**（95% CI `[-0.10%, +0.12%]`，满足 `-1%` 非劣效），热段仅增 `+0.022%`，i-TLB 缺失 `-0.7%` | 256 KiB L1 i-TLB 严苛守卫（跨页调用权增幅 $\le 0.5\%$） |
| **无效负载 D：小核心 / 低前端压力负载**（`zstd`、`bench_compute_tight`、`bench_dram_chase`） | 热代码 $\le 2\text{ KiB}$，或冲突强度 $< 0.001$（DSB 交付占比 `98.6%–99.99%`） | **无优化空间，严格 0 B 机器码改动** | Gate 1 / Gate 2b 自动跳过，`compare_elf.py` 验证逐字节一致 |
| **无效负载 E：非 x86 / 非 ELF / 非重定位 / 无 Profile / 插桩或冲突选项** | `!BC.isX86() || !BC.isELF() || !BC.HasRelocations || !BC.NumProfiledFuncs || Instrument || UseOldText` 或指定显式排布/填充标志 | **不适用，安全跳过** | 入口守卫无条件输出跳过原因并返回 `Error::success()` |

---

## 2. 优化设计

### 2.1 总体流水线位置与设计原则

我们在 `BinaryPassManager` 中将独立、默认关闭的 **`CacheSetColoring`** Pass（`--icache-set-coloring`）插入于 `AlignerPass` 之后、`ReorderData` / `PatchEntries` / `FinalizeFunctions` 之前。该插入点保证：

1. 基本块重排（`ext-tsp`）、函数重排（`cdsort` / `hfsort`）、冷热切分（`SplitFunctions`）、尾调用优化（`SCTC`）、窥孔优化与 `AlignerPass` 均已完成，各热函数主片段的指令序列、基本块对齐和函数对齐约束已收敛；
2. Pass 仅修改 `OutputBinaryFunctions` 中允许变动的同节热函数顺序，以及函数符号前不可执行的 `CacheColorPadding` 填充字节，**不改动任何指令编码、基本块 CFG、CFI、异常表或 DWARF 语义**；
3. **三类指标严格区分**：本设计显式区分（a）Pass 内部面向主片段（`MainFragment`）的优化目标函数估计值、（b）`BinaryEmitter` 发射后的真实地址 `CacheMetrics::printAll()` 静态诊断值（覆盖全部带 Profile 的代码片段）、以及（c）物理机硬件 PMU 实测计数器值，避免将模型代理指标等同于真实硬件行为。

```mermaid
flowchart LR
    A["ReorderBasicBlocks + SplitFunctions"] --> B["ReorderFunctions (cdsort/hfsort) + PopulateOutputFunctions"]
    B --> C["SCTC + Peepholes + AssignSections + AlignerPass"]
    C --> D{"--icache-set-coloring ?"}
    D -- "false (默认)" --> H["ReorderData + PatchEntries + FinalizeFunctions + BinaryEmitter"]
    D -- "true" --> E["CacheSetColoring Pass"]
    subgraph E_sub ["CacheSetColoring 入口守卫、启发式建模与两阶段优化"]
        E1["1. 入口与冲突选项检查 (x86/ELF/Relocs/Profile + 10 项显式布局选项)"] --> E2["2. 全主节流式布局建模 (含不可修改固定函数占位 + 常量岛退出)"]
        E2 --> E3["3. BB 绝对偏移热行去重 + Direct/2-Hop 协同图 + Gate 1 & Gate 2"]
        E3 -- "无需优化" --> E7["安全跳过: 0 字节机器码改动"]
        E3 -- "存在显著冲突" --> E4["4. Stage 1: 同 4KB 页 + 函数身份对齐/跨页不变式交换 (0B 膨胀)"]
        E4 --> E5["5. Stage 2: 刚性后缀平移 + 精确前缀-后缀循环移位着色填充 (<=3%)"]
        E5 --> E6["6. 全局增益提交守卫 (RelGain >= MinGainPct ? 提交 : 全量回滚)"]
    end
    E --> H
    H --> I["CacheMetrics::printAll (按用户几何参数输出真实地址 L1I/DSB 诊断)"]
```

### 2.2 精确基本块偏移热行提取与 Inverse-Simpson 启发式过载惩罚模型

朴素的“等权活跃行计数”（统计热度超过阈值的所有 64 B 缓存行）在包含长尾温路径或上万个函数的二进制（如 Clang）上会被低频行填满所有组，掩盖真正高频争用的核心热点。

为此，本设计为每个可发射的主节函数预先计算所有带正执行计数基本块的相对偏移段 `BlockSpan{Offset, Size, Heat}`；在每次布局评估 `evaluateLayout()` 中，**先将每个 `BlockSpan` 加上函数当前起始地址得到绝对地址，再按缓存行大小 $L$ 整除映射至缓存行号，并对共享同一 64 B 缓存行的相邻基本块取最高热度去重**（`Heat = max(Heat, Span.Heat)`），彻底消除跨行边界对齐误差与同行重复计数。

将每条热缓存行热度归一化为无溢出权重 $w_l = h_l / H_{\max} \in (0, 1]$，对每个 L1I 组 $s \in [0, S_{\text{L1I}})$ 与 DSB 组 $d \in [0, S_{\text{DSB}})$ 累计一阶矩与二阶矩：

$$M_1[s] = \sum_{l \in s} w_l, \qquad M_2[s] = \sum_{l \in s} w_l^2, \qquad W_{\text{eff}}(s) = \frac{M_1[s]^2}{M_2[s]}$$

并定义**分段超线性启发式过载惩罚（Heuristic Superlinear Overload Penalty）**：

$$J_{\text{L1I}} = \sum_{s=0}^{S_{\text{L1I}}-1} \mathbb{I}\!\left[W_{\text{eff}}^{\text{L1I}}(s) > W_{\text{L1I}}(1 + \varepsilon)\right]\cdot \frac{W_{\text{eff}}^{\text{L1I}}(s) - W_{\text{L1I}}}{W_{\text{L1I}}} \cdot \text{Heat}_{\text{L1I}}[s]$$

$$J_{\text{DSB}} = \sum_{d=0}^{S_{\text{DSB}}-1} \mathbb{I}\!\left[W_{\text{eff}}^{\text{DSB}}(d) > W_{\text{DSB}}^{\text{eff}}(1 + \varepsilon)\right]\cdot \frac{W_{\text{eff}}^{\text{DSB}}(d) - W_{\text{DSB}}^{\text{eff}}}{W_{\text{DSB}}^{\text{eff}}} \cdot \text{Heat}_{\text{DSB}}[d]$$

其中 $\varepsilon = 10^{-10}$ 为浮点边界容差（`CacheSetColoring::overloaded()`，避免 $k$ 条等权行恰好等于 $W$ 路时因 IEEE-754 舍入误判过载），$W_{\text{DSB}}^{\text{eff}} = \max(1, \lfloor W_{\text{DSB}}/2 \rfloor)$（默认 $4$）为 Ice Lake 单条密集 64 B 行占用约 2 路 DSB 的经验代理阈值。该代理模型的三个实用特性是：
1. **等权精确退化**：组内 $k$ 条等热行满足 $W_{\text{eff}}(s) = k$；
2. **自然抑制低频长尾噪声**：1 条极热行（$h=1000$）与 22 条温行（$h=31$）共存时 $W_{\text{eff}} = 2.77 \le 8$，不会误判为过载；
3. **前缀-后缀线性可加性**：$M_1[s]$、$M_2[s]$ 与 $\text{Heat}[s]$ 均对不相交的前缀与后缀线性可加，使 Stage 2 可以在 $O(S_{\text{L1I}} + S_{\text{DSB}})$ 时间内精确评估任意切分点循环移位后的组过载变化。（注：该复合目标为工程启发式代理而非关于原始行热度的全局严格凸函数，最终效果以硬件 PMU 实测为准。）

### 2.3 协同执行图与核心热行位掩码

复用 `buildCallGraph()` 构建无向加权协同执行图 $G=(V,E,w)$：
- **直接调用边**：累加 $u \to v$ 的运行期调用权重；
- **2-Hop 同调用者兄弟边**（可通过 `--icache-coloring-sibling-weight=0` 关闭）：对每个热调用者取前 $K_{\text{sib}}=32$ 个最热被调用者，向兄弟对添加 $\frac{\alpha_{\text{sib}}}{\max(1,m-1)}\min(w(u,v_a), w(u,v_b))$（默认 $\alpha_{\text{sib}}=0.25$）；
- **核心热行掩码（支持至多 256 组）**：仅将热度不低于该函数自身峰值 1/4 的核心热行写入定长 256 位位掩码 `SetMask`（`uint64_t Words[4]`，覆盖 `--icache-sets` / `--dsb-sets` $\le 256$），对过载组上协同边交集施加别名惩罚 $J_{\text{coexec}}$，总代理目标为：
  $$J_{\text{total}} = J_{\text{L1I}} + \lambda_{\text{DSB}} \cdot J_{\text{DSB}} + J_{\text{coexec}}$$

### 2.4 安全守卫、严格不变式与两阶段优化

1. **入口与冲突选项守卫**：
   - 仅在 `x86` + `ELF` + `HasRelocations` + `NumProfiledFuncs > 0` + `!Instrument` + `!UseOldText` 时运行；
   - 检测到以下 10 个显式布局、顺序导出或对齐调试选项之一时直接跳过，避免覆盖用户约束或 `--dump-cg` 输出：`function-order`, `generate-function-order`, `generate-link-sections`, `dump-cg`, `break-funcs`, `mark-funcs`, `pad-funcs`, `pad-funcs-before`, `x86-align-branch-boundary`, `x86-branches-within-32B-boundaries`；
   - 校验几何参数合法性（$1 \le S_{\text{L1I}} \le 256$，$S_{\text{DSB}} \le 256$，$L$ 为 2 的幂且 $\le 4096$，浮点参数有限非负），遇到包含常量岛（`hasConstantIsland()`）的函数时安全退出。
2. **全主节流式占位与门控**：
   - 将主节全部可发射函数保留在流式模拟序列 `HotFuncs` 中（非候选函数标记 `CanModify = false` 锁定顺序且不可填充，精确占据真实发射字节流空间）；
   - **Gate 1（最小组周期门控）**：热段总字节 $\le \min(S_{\text{L1I}}, S_{\text{DSB}})\cdot L$（默认 2048 B；当 `--dsb-sets=0` 时为 $S_{\text{L1I}}\cdot L$）直接跳过；
   - **Gate 2（冲突强度门控）**：$J_{\text{total}} \le 10^{-9}$ 或 $J_{\text{total}} / \sum h_l < 0.001$ 直接跳过；
   - **硬件感知 L1 i-TLB 守卫**：当热代码超过 Ice Lake 64-entry L1 i-TLB 覆盖范围（$256\text{ KiB}$）时，跨页直接调用权上限严格为 `InitEval.ITLBCrossWeight * 1.005`（$\le 0.5\%$）；当完全落入 $256\text{ KiB}$ 内时允许 `ITLBCrossWeight * 1.05 + 0.05 * TotalDirectCallWeight`。
3. **Stage 1：同 4 KiB 页内、函数身份不变式保护的零膨胀交换（`swap` / `hybrid`）**：
   - 在至多 256 个冲突热函数的局部窗口（默认 8）内搜索同 4 KiB 页交换对；
   - **严格不变式检查**：要求交换后 `CandEval.EndAddr[J] == CurEval.EndAddr[J]` 与 `CandEval.TotalHotBytes == InitEval.TotalHotBytes`（确保 0 字节热段增长且下游函数地址纹丝不动），并对区间 `[I..J]` 内每个函数按**函数身份**（而非槽位索引）逐一核验：
     - 起始页 `StartAddr / 4096` 与结束页 `(EndAddr - 1) / 4096` 均不跨页漂移；
     - 原先按 `LineSize`（64 B DSB 窗口）或函数自身 `Align` 对齐的函数，交换后仍保持同等对齐。
4. **Stage 2：刚性后缀平移的预算化着色填充（`pad` / `hybrid`）**：
   - 仅当填充增量 `DeltaPad` 为 `LineSize` 整数倍、满足单函数上限 `--icache-coloring-max-pad-bytes`（默认 512 B）与全局预算 `<= InitEval.TotalHotBytes + MaxTotalPadBytes`（默认 `3.0%`）时才纳入候选；
   - **刚性后缀平移不变式**：要求对候选点 `BestIdx` 及所有下游函数，新地址严格满足 `StartAddr[I] == CurEval.StartAddr[I] + DeltaPad`、`EndAddr[I] == CurEval.EndAddr[I] + DeltaPad` 且 `DeltaPad % Align == 0`，保证不引入隐藏对齐膨胀、不破坏下游 64 B DSB 窗口对齐；
   - 提交前校验相对冲突分降幅 $\ge$ `--icache-coloring-min-gain-pct`（默认 `1.0%`）且 `CurEval.TotalHotBytes == InitEval.TotalHotBytes + UsedPadBytes`，否则完全回滚。

---

## 3. 实现细节

### 3.1 代码修改清单（严格收敛于 `bolt/` 内 13 个文件）

补丁 [bolt-icache-set-coloring.patch](./patch/bolt-icache-set-coloring.patch) 基于主线 `d7d073ce6c465a4260261006fe09275853c19b62` 生成，未改动任何 `llvm/` 或 `clang/` 代码，共 13 个文件（+1695 / -1 行）：

| 文件路径 | 类型 | 行数 | 核心改动 |
|---|---|---:|---|
| `bolt/include/bolt/Passes/CacheSetColoring.h` | 新增 | +58 | 声明 `CacheSetColoring` Pass、`ColoringMode`、几何校验 `validGeometry()`、浮点容差判定 `overloaded()`，导出 CLI 几何选项供 `CacheMetrics` 共用 |
| `bolt/lib/Passes/CacheSetColoring.cpp` | 新增 | +1011 | 完整实现 13 个公开 CLI 选项、全主节占位模拟、绝对地址 BB 热行去重、256 位 `SetMask`、2-hop 协同图、Inverse-Simpson 启发式过载模型、函数身份不变式页内交换、刚性后缀平移着色填充及全套入口/冲突选项守卫 |
| `bolt/include/bolt/Core/BinaryFunction.h` | 修改 | +17 | 新增 `CacheColorPadding` 字段与访问器，以及 `updateIndex()` 供后置重排同步更新输出流索引 |
| `bolt/lib/Core/BinaryFunction.cpp` | 修改 | +1/-1 | `requiresAddressMap()` 纳入 `opts::PrintCacheMetrics`，使非 `-g` 二进制在 `--print-cache-metrics` 下也能获取真实发射基本块地址 |
| `bolt/lib/Core/BinaryEmitter.cpp` | 修改 | +10 | 仅对重定位模式主片段（`FF.isMainFragment() && BC.HasRelocations`）在函数标签前发射 `CacheColorPadding` 零字节填充 |
| `bolt/lib/Passes/CacheMetrics.cpp` | 修改 | +163 | 按用户配置的 `--icache-sets/ways/line-size` 与 `--dsb-sets/ways` 在发射后真实地址空间输出 L1I/DSB 冲突诊断，使用统一 `overloaded()` 判定，`--dsb-sets=0` 时省略 DSB 行，并显式标注 `(proxy: N effective ways)` |
| `bolt/lib/Passes/CMakeLists.txt` | 修改 | +1 | 将 `CacheSetColoring.cpp` 注册至 `LLVMBOLTPasses` |
| `bolt/lib/Rewrite/BinaryPassManager.cpp` | 修改 | +8 | 在 `AlignerPass` 之后注册受 `opts::ICacheSetColoring` 门控的 `CacheSetColoring` Pass 及隐藏调试开关 `--print-icache-coloring` |
| `bolt/docs/CommandLineArgumentReference.md` | 修改 | +58 | 按字母序补全全部 13 个 `--dsb-*` 与 `--icache-*` CLI 选项说明 |
| `bolt/test/X86/icache-set-coloring-gate.s` | 新增 | +59 | 单元测试：验证默认关闭、小二进制门控跳过、`.text` 逐字节无差异（`cmp`）及 `--print-cache-metrics` 输出 |
| `bolt/test/X86/icache-set-coloring-pad.s` | 新增 | +125 | 确定性汇编测试：128 组宽几何（>64 位掩码）、`--dsb-sets=0` 省略 DSB、验证 64 B 填充后实际符号偏移、预算/单函数上限/最小增益回滚、恰好等于相联度边界不误报及 `--function-order` 跳过与 `.text` 逐字节一致 |
| `bolt/test/X86/icache-set-coloring-swap.s` | 新增 | +78 | 确定性汇编测试：零膨胀页内交换验证符号顺序重排（冲突分 `2500.0→1500.0`）以及高阈值回滚恢复原调用偏移与 `.text` 逐字节一致 |
| `bolt/test/runtime/X86/icache-set-coloring-conflict.c` | 新增 | +106 | 端到端运行期测试：真实插桩 Profile 下覆盖 `hybrid`/`swap`/`pad` 三模式、自定义几何 `4x2`/`2x2` 诊断输出、`--verify-cfg` 及运行输出逐字节 `diff` |

### 3.2 偏移模拟与 `BinaryEmitter` 对齐一致性

`advanceFunctionOffset()` 严格复现 `BinaryEmitter::emitFunction()` 的顺序：（1）`MinAlign`；（2）受 `MaxAlignBytes` 限制的 `Align`；（3）用户 `--pad-funcs-before`；（4）`CacheColorPadding`。在实际重定位输出中，新热代码段按页对齐（$\ge 4096\text{ B}$）发射，配合刚性后缀平移不变式，实测 `bench_vm_dispatch`（`+1,920 B`）、`bench_pipeline_conflict`（`+1,216 B`）和 `lua`（`+512 B`）的实际 ELF 热段增量与模型预测的填充字节**逐字节完全相等**（见 `elf_checks.csv`）。

---

## 4. 实验验证

### 4.1 实验环境与严谨测量方法学

- **硬件与系统**：裸机 2× Intel Xeon Platinum 8380（Ice Lake-SP，2.30 GHz，L1I 32 KiB 8-way 64 组 / DSB 32 组 8-way / L1 i-TLB 64-entry 4 KiB），251 GiB RAM，Ubuntu 22.04.5，Linux 6.8，`kernel.perf_event_paranoid = 1`。
- **工具链与负载构建**：`llvm-bolt`、`merge-fdata`、`perf2bolt` 与 `bolt_rt` 基于主线 `d7d073ce6c46` 以 `Release + LLVM_ENABLE_ASSERTIONS=ON` 编译（`bolt/` 新增与修改代码 0 警告 0 错误）。所有 8 个负载均保留重定位信息（`-Wl,-q`；7 个负载为 `-O2 -no-pie -Wl,-q`，`clang-relocs` 为 PIE `-Wl,-q`），通过统一驱动 [matrix.py](./scripts/matrix.py) 与 [server_master.sh](./scripts/server_master.sh) 执行全链路实验，并为每个 Profile 生成包含二进制/输入/Profile SHA-256 指纹的 `*.profile.json` 清单。
- **各负载真实硬件 LBR 采样配置**：`perf record -e cycles:u -j any,u -F <Hz>` + `perf2bolt`（拒绝空或全零分支记录）：
  - `8000 Hz`：`bench_vm_dispatch`、`bench_pipeline_conflict`、`lua`、`zstd`、`bench_compute_tight`、`bench_dram_chase`；
  - `4000 Hz`：`sqlite3`；
  - `2000 Hz`：`clang`（276 MiB，避免超大 `perf.data` 采样过载）。
- **BOLT 基线与评测协议**：基线 `bolt-default` 启用 `--relocs --reorder-blocks=ext-tsp --reorder-functions=cdsort --split-functions --split-all-cold --print-cache-metrics --dyno-stats`。评测脚本 [run_bench.py](./scripts/run_bench.py) 绑定 `CPU 8`，每配置预热 1 轮后执行 **5–11 轮固定随机种子随机区组（Randomized Block）交替测试**（8 负载总计 **391 次计时采样 + 43 次预热**）。采集 6 个用户态 PMU 事件（`cycles:u`, `instructions:u`, `L1-icache-load-misses:u`, `iTLB-load-misses:u`, `idq.dsb_uops:u`, `idq.mite_uops:u`），实测全 8 负载 **`pmu_min_active_pct = 100.0%`（零复用）**。统计采用 **10,000 次配对区组 Bootstrap（Paired Block Bootstrap）百分位 95% 置信区间**，并以 **`CI_lo > -1.0%`** 检验非劣效性（Non-Inferiority, NI）；DSB 指标准确定义为 **DSB 交付微操作占比** $\text{dsb\_share\_pct} = \frac{\text{idq.dsb\_uops}}{\text{idq.dsb\_uops} + \text{idq.mite\_uops}}$。

### 4.2 正确性、回归测试与 ELF 机器码一致性验证

1. **LLVM BOLT 全量 Lit 回归测试**（`Release + Assertions`，见 [check_bolt_full.log](./results/logs/check_bolt_full.log) 与 [lit_new_tests.log](./results/logs/lit_new_tests.log)）：
   - 全量 `ninja check-bolt`（共发现 **838** 项）：**547 Passed，290 Unsupported（非 X86 / 非 Linux / 外部目标测试），1 Expectedly Failed，0 Failed**（耗时 3.34 s）；
   - 4 个新增测试（`gate.s`、`pad.s`、`swap.s`、`conflict.c`）：**4/4 Passed（100.00%，耗时 0.84 s）**；
   - 评测统计脚本单元测试 [test_bench.py](./scripts/test_bench.py)：**12/12 Passed**。
2. **全 8 负载输出逐字节等价性**：全部 391 次运行（含 `clang` 编译 `sqlite3.c` 输出的完整汇编以及 `zstd` 压缩 212 MiB `corpus.bin` 生成的压缩流）的 **SHA-256 校验和 100% 一致**。
3. **ELF 机器码与函数符号等价性门控**（[compare_elf.py](./scripts/compare_elf.py) → [elf_checks.csv](./results/elf_checks.csv)）：
   - 在全部 **27 组**优化对照（16 组 `committed`、9 组 `skipped`、2 组 `no-change`）中 **27/27 全部通过**；
   - 对全部 **11 组 `skipped` / `no-change` 配置**（`bench_vm_dispatch/color-swap`、`bench_pipeline_conflict/color-swap`、`sqlite3` 全 5 组、`lua/color-nodsb`、`zstd/color-hybrid`、`bench_compute_tight/color-hybrid`、`bench_dram_chase/color-hybrid`），`compare_elf.py` 严格证明其**全部可执行节（`SHF_EXECINSTR`）机器码字节、全部已定义函数符号名/地址/大小/顺序以及 `__hot_start`/`__hot_end` 跨度与 `bolt-default` 逐字节完全一致**（仅 ELF 命令行注记 metadata 存在 48–80 B 差异）。这从根本上以确定性二进制证据证明了“门控跳过/回滚配置零代码回归”，而不依赖带噪声的计时区间。

### 4.3 全量 8 负载核心硬件 PMU 与实机性能结果

下表汇总全部 8 个负载在 `color-hybrid` 相对 `bolt-default` 的实机零复用 PMU 结果（正百分比表示周期/墙钟降低、性能更快；负百分比表示硬件事件数下降）：

| 负载（类型 / 轮数） | `bolt-default` Cycles (IPC) | `color-hybrid` Cycles (IPC) | **Cycles 降幅 vs BOLT**（95% 配对 CI / NI） | Wall 降幅 vs BOLT | 总提速 vs `no-bolt` | **L1I 缺失变化**（MPKI） | **MITE uops 变化**（`dsb_share_pct`） | i-TLB 变化 | 实际热段增量（ELF） |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **VM Dispatcher 24-op**（周期冲突, 11轮） | 2135.4M (0.792) | **1508.5M (1.121)** | **`+29.36%`** `[+29.28, +29.44]` (NI✓) | **`+27.11%`** | **`+24.34%`** | **`-83.7%`** (60.92→9.92) | **`-86.4%`** (31.33%→**92.69%**) | `-49.0%` | +1,920 B (+1.95%) |
| **Pipeline 20-stage**（2KB DSB冲突, 11轮） | 524.5M (2.830) | **513.4M (2.891)** | **`+2.11%`** `[+2.07, +2.17]` (NI✓) | **`+1.80%`** | **`+9.52%`** | **`-5.7%`** (16.09→15.17) | **`-57.7%`** (29.65%→**70.08%**) | `-1.9%` | +1,216 B (+2.96%) |
| **Lua 5.4 VM**（真实解释器, 9轮） | 938.3M (3.070) | **924.6M (3.111)** | `+1.46%` `[-2.57, +6.73]` (未显著) | `+2.09%` (NI✓) | `+4.76%` | `-5.0%` (0.06→0.06) | **`-6.3%`** (92.08%→92.56%) | `+26.5%` | +512 B (+1.38%) |
| **SQLite3 Engine**（真实数据库, 9轮） | 1511.0M (2.653) | 1515.9M (2.644) | `-0.32%` `[-0.87, +0.37]` (NI✓) | `+0.17%` | `+4.52%` | `+0.5%` (0.07→0.07) | `+3.4%` (96.44%→96.30%) | `-5.6%` | **0 B（Gate 2b 跳过，ELF 逐字节一致）** |
| **Clang-24 228MB**（超大工作集, 5轮） | 60663.1M (1.709) | **60640.0M (1.710)** | **`+0.04%`** `[-0.10, +0.12]` (NI✓) | **`+0.01%`** (NI✓) | **`+15.33%`** | `+0.3%` (21.56→21.62) | `+0.1%` (52.63%→52.60%) | **`-0.7%`** | +896 B (+0.022%) |
| **Zstd 压缩**（负例1, 9轮） | 1015.7M (2.376) | 1003.5M (2.409) | `+1.20%` `[-2.13, +3.37]` (纯噪声) | `+0.33%` | `-0.06%` | `+1.8%` (0.26→0.26) | `+1.2%` (99.18%→99.17%) | `+5.6%` | **0 B（Gate 2b 跳过，ELF 逐字节一致）** |
| **Compute Tight**（负例2, 9轮） | 1192.0M (2.492) | 1192.0M (2.492) | **`+0.00%`** `[-0.00, +0.00]` (NI✓) | `-0.14%` | `+0.01%` | `+0.4%` (0.00→0.00) | `-1.1%` (99.99%→99.99%) | `+2.1%` | **0 B（Gate 1 跳过，ELF 逐字节一致）** |
| **DRAM Chase 64MB**（负例3, 9轮） | 1679.1M (0.168) | 1681.9M (0.167) | `-0.16%` `[-0.82, +0.59]` (NI✓) | `-0.02%` | `-0.58%` | `+0.6%` (0.05→0.05) | `+0.9%` (98.62%→98.61%) | `+11.7%` | **0 B（Gate 1 跳过，ELF 逐字节一致）** |

![Figure 1. Cycle & Wall-Time Reduction vs. BOLT Default](./figures/fig1_speedup_overview.svg)

![Figure 2. Hardware PMU Frontend Counter Change](./figures/fig2_pmu_frontend_breakdown.svg)

**关键数据解读**：
1. **逆转主线 BOLT 组冲突退化并验证 DSB 建模价值（`bench_vm_dispatch`）**：主线 `bolt-default` 相对 `no-bolt` 倒退 `-7.10%` cycles。开启 `color-hybrid` 后仅用 `+1,920 B (+1.95%)` 填充将模型 DSB 过载组从 `29 → 0`（L1I 过载组 `61 → 31`），实机 L1I 缺失暴降 **`-83.7%`**、MITE uops 暴降 **`-86.4%`**、DSB 交付占比从 `31.33%` 跃升至 **`92.69%`**、IPC 从 `0.792` 提升至 **`1.121`（+41.5%）**，相对 `bolt-default` 实现 **`+29.36%`** cycles 提速（95% CI `[+29.28%, +29.44%]`；相对 `no-bolt` 提速 **`+24.34%`**）。
2. **2 KiB DSB 冲突缓解（`bench_pipeline_conflict`）**：在 `bolt-default` 已相对 `no-bolt` 提速 `+7.57%` 的基础上，`color-hybrid` 用 `+1,216 B (+2.96%)` 填充将 MITE uops 降低 **`-57.7%`**（`dsb_share_pct` 从 `29.65%` 升至 **`70.08%`**），再叠加 **`+2.11%`** cycles 降幅（95% CI `[+2.07%, +2.17%]`，总提速 **`+9.52%`**）。
3. **真实应用 `Lua 5.4`、`SQLite3` 与 `Clang-24` 的诚实表现**：
   - **`Lua 5.4`**：`color-hybrid` 提交 1 对交换 + 5 处填充（`+512 B, +1.38%`），将主片段冲突分降低 `-83.73%`，实机 MITE uops 降低 `-6.3%`、L1I 缺失降低 `-5.0%`、墙钟点估计 `+2.09%`（`NI=met`）、cycles 点估计 `+1.46%`（但 9 轮配对 95% CI 为 `[-2.57%, +6.73%]`，跨零未达统计显著，且 i-TLB 缺失因小基数 `9.7K → 12.2K` 出现波动）。
   - **`SQLite3`**：由于其热段（24.5 KiB）下主片段整体冲突强度仅 `0.00006 < 0.001`（L1I `eff-ways=2.7/8`，DSB `eff-ways=4.3/4`），Gate 2b 直接跳过，ELF 二进制与 `bolt-default` 逐字节一致，cycles 波动 `-0.32%`（`[-0.87%, +0.37%]`，`NI=met`）纯属运行期抖动。
   - **`Clang-24`（228 MiB）**：在 256 KiB i-TLB 守卫下，`color-hybrid` 执行 22 对页内交换 + 8 处极小填充（实际热段仅增 `+896 B, +0.022%`），模型冲突分从 `18.16M` 降至 `16.59M (-8.66%)`；而在发射后覆盖全部 11,922 个带 Profile 函数的 `CacheMetrics` 中，L1I `eff-ways` 从 `135.8` 降至 `126.2`（溢出分 `-2.8%`）、DSB `eff-ways` 从 `217.0` 降至 `205.9`（溢出分 `+0.5%`）、调用边别名率微调（L1I `1.72% → 1.79%`，DSB `2.73% → 2.86%`）。实机 PMU cycles **`+0.04%`**（95% CI `[-0.10%, +0.12%]`，`NI=met`）、墙钟 **`+0.01%`**（`NI=met`）、i-TLB 缺失 **`-0.7%`**——清晰证明 3.85 MiB 超大工作集受容量缺失主导，同时证明本 Pass 在工业级大二进制上实现了无回退安全落地。

### 4.4 消融实验（Ablation Study）与三层指标对照

下表汇总全部 5 种消融配置（`color-swap` 仅交换、`color-pad` 仅填充、`color-nodsb` 关闭 DSB 建模、`color-nosib` 关闭 2-hop 兄弟边、`color-hybrid` 完整混合）的实机 cycles 降幅（含 95% CI）与 Pass 模型 / 发射后 `CacheMetrics` 摘要：

| 负载 | `color-swap` (0B) | `color-pad` (仅填充) | `color-nodsb` (`--dsb-sets=0`) | `color-nosib` (`sibling=0`) | **`color-hybrid` (完整)** | Pass 模型冲突分变化 (`hybrid`) | 发射后 `CacheMetrics` (`bolt-default → hybrid`) |
|---|---:|---:|---:|---:|---:|---|---|
| **VM Dispatcher** | `+0.04%` (回滚, ELF 一致) | **`+29.30%`** `[+29.21,+29.42]` | **`+19.72%`** `[+19.59,+19.90]` | **`+29.37%`** `[+29.27,+29.46]` | **`+29.36%`** `[+29.28,+29.44]` | `899.6K → 80.9K` (**-91.01%**) | L1I 超配 `61→30`, DSB 超配 **`29→0`** (`eff 46.6→4.0`) |
| **Pipeline** | `-0.02%` (回滚, ELF 一致) | **`+2.16%`** `[+2.12,+2.21]` | **`+4.15%`** `[+4.07,+4.25]` | **`+2.16%`** `[+2.10,+2.21]` | **`+2.11%`** `[+2.07,+2.17]` | `437.3K → 304.1K` (**-30.46%**) | L1I 超配 `58→22`, 别名 `L1I 10%→5% / DSB 25%→10%` |
| **Lua 5.4** | `-1.56%` `[-3.97,+3.20]` | `+0.20%` `[-1.83,+1.93]` | `-0.25%` (跳过, ELF 一致) | `+0.16%` `[-2.16,+5.39]` | `+1.46%` `[-2.57,+6.73]` | `128.8 → 21.0` (**-83.73%**) | DSB 超配 `6→5` (L1I `0→0`) |
| **SQLite3** | `-0.35%` (跳过) | `-1.00%` (跳过) | `-0.75%` (跳过) | `-0.07%` (跳过) | `-0.32%` (跳过, ELF 一致) | 门控跳过 (`severity=0.00006`) | 逐字节不变 (`L1I 0, DSB 2`) |
| **Clang-24** | `-0.08%` `[-0.45,+0.02]` | `-0.08%` `[-0.23,+0.02]` | `-0.04%` `[-0.11,+0.07]` | N/A | **`+0.04%`** `[-0.10,+0.12]` | `18.16M → 16.59M` (**-8.66%**) | `L1I eff 135.8→126.2`, `DSB eff 217.0→205.9` |

![Figure 3. Ablation Study Across Mitigation Modes](./figures/fig3_ablation_study.svg)

**消融实验的客观科学结论**：
1. **Stage 2 着色填充是周期步长冲突收益的决定性驱动力**：在 `bench_vm_dispatch` 与 `bench_pipeline_conflict` 中，`color-swap` 无法改变 2 KiB/4 KiB 周期步长而自动回滚（0 B 改动）；而 `color-pad` 与 `color-hybrid` 几乎释放全部加速比。
2. **联合 DSB 建模的双面实证（重要发现）**：
   - 在 `bench_vm_dispatch` 上，开启 DSB 建模带来**统计高度显著的 `+9.64` 个百分点额外提速**：`color-nodsb` 仅填充 3 个函数（`+384 B`）即在 L1I 目标上停止，仅达 `+19.72%`（DSB 交付占比 `64.15%`）；而 `color-hybrid` 进一步识别并清零全部 29 个过载 DSB 组（`+1,920 B`），将 DSB 交付占比推升至 `92.69%`，cycles 提速跃升至 **`+29.36%`**；在 `Lua 5.4` 上，关闭 DSB 后 Pass 也因 L1I 未过载而直接跳过。
   - 相反，在 `bench_pipeline_conflict` 上，当 3% 填充预算（`+1,216 B`）被耗尽时，尽管 `color-hybrid` 比 `color-nodsb` 更大幅度降低了 MITE uops（`-57.7%` vs `-43.9%`，DSB 交付占比 `70.08%` vs `60.36%`），但 `color-nodsb` 反而取得了更高的 cycles 提速（**`+4.15%`** vs **`+2.11%`**）。这说明当 3% 预算受限时，固定 4 路代理权重（`--dsb-weight=0.5`）过度偏向 DSB 均摊可能与 L1I 行配对或前端分支窗口/BTB 对齐存在权衡。
3. **2-Hop 兄弟边（`color-nosib`）未见独立显著收益**：在所有测试负载上，`color-nosib` 与 `color-hybrid` 的填充决策几乎一致，cycles 在 95% CI 内无统计学差异（如 `bench_vm_dispatch`: `+29.37%` vs `+29.36%`；`bench_pipeline_conflict`: `+2.16%` vs `+2.11%`；`lua`: `+0.16%` vs `+1.46%` 且宽 CI 重叠）。该组件目前主要作为协同图的扩展机制保留，默认权重不造成性能损失，但尚未在现有基准上证明独立增益。

### 4.5 BOLT 构建期耗时与二进制体积开销

基于 [bolt_overhead.csv](./results/bolt_overhead.csv) 与 [elf_checks.csv](./results/elf_checks.csv) 实测（16 线程，`bolt-default` vs `color-hybrid`）：

| 负载 | `bolt-default` 耗时 | `color-hybrid` 耗时 | 额外优化耗时 | 输出文件大小变化（字节） | 可执行节净增量（`exec_delta`） | 热段净增量（`hot_delta`） |
|---|---:|---:|---:|---:|---:|---:|
| `bench_vm_dispatch` | 0.082 s | 0.080 s | -0.002 s | 6,299,776 → 6,299,824 (+48 B) | +1,920 B (+0.972%) | +1,920 B (+1.947%) |
| `bench_pipeline_conflict` | 0.039 s | 0.057 s | +0.018 s | 6,299,040 → 6,299,088 (+48 B) | +1,216 B (+1.467%) | +1,216 B (+2.955%) |
| `sqlite3`（跳过） | 0.339 s | 0.355 s | +0.016 s | 6,590,976 → 6,591,040 (+64 B) | **0 B (0.000%)** | **0 B (0.000%)** |
| `lua` | 0.155 s | 0.167 s | +0.012 s | 6,404,080 → 6,404,128 (+48 B) | +512 B (+0.193%) | +512 B (+1.377%) |
| `zstd`（跳过） | 0.188 s | 0.221 s | +0.033 s | 6,458,976 → 6,459,024 (+48 B) | **0 B (0.000%)** | **0 B (0.000%)** |
| `bench_compute_tight`（跳过） | 0.026 s | 0.025 s | -0.001 s | 6,297,392 → 6,297,440 (+48 B) | **0 B (0.000%)** | **0 B (0.000%)** |
| `bench_dram_chase`（跳过） | 0.026 s | 0.025 s | -0.001 s | 6,297,728 → 6,297,776 (+48 B) | **0 B (0.000%)** | **0 B (0.000%)** |
| **`clang-24`（228 MiB）** | **27.014 s** | **45.362 s** | **+18.348 s (+67.9%)** | 229,023,696 → 229,024,528 (+832 B) | **+768 B (+0.0006%)** | **+896 B (+0.022%)** |

> **开销说明**：中小规模负载的额外 Pass 耗时均在 `0.03 s` 以内；在包含 166,111 个函数（10,672 个热函数）的 228 MiB `clang-24` 上，由于 v4 修复后完整保留全部主节函数并在 Stage 1 页内交换与 Stage 2 候选复核中精确重算所有基本块偏移，构建期额外耗时为 `+18.35 s`（从 27.0 s 增至 45.4 s），该计算开销属于后续可增量优化的工程项（见第 5 节）。同时注记：在 `clang/color-swap` 下，可执行节净增量严格为 `0 B`（`122,793,364 → 122,793,364 B`），`__hot_end - __hot_start` 的 `+128 B (+0.003%)` 源于 BOLT 链接发射时热段边界对齐。

### 4.6 Docker 交付镜像与全 8 负载容器验收

Docker 镜像 `bolt-icache-coloring:latest`（Image ID：`68244ce11fb6`，压缩导出包 [bolt-icache-coloring-docker.tar.gz](https://github.com/Zephyr-777/bolt-icache-coloring/releases/download/v1.0/bolt-icache-coloring-docker.tar.gz) 大小 **339 MiB**，SHA-256 `296eef1326102478f24c3575bc2ffcc039e3630b3a18f757566bfece930d97d8`）基于 [Dockerfile](./docker/Dockerfile) 构建，并与宿主机共用同一套统一入口脚本 [matrix.py](./scripts/matrix.py)（`--docker` 模式）和 [compare_elf.py](./scripts/compare_elf.py)，内置：

- 主线 `d7d073ce6c46` 编译的 `llvm-bolt` / `perf2bolt` / `merge-fdata` 及 `libbolt_rt*.a`；
- **全部 8 个 `-Wl,-q` 预编译负载**（含 276 MiB `clang-relocs` + Clang 资源头文件 + `libc6-dev` + `sqlite3.c` + 真实 212 MiB `corpus.bin`）；
- 全部 8 个实机 LBR `.fdata` Profile 与 `*.profile.json` SHA-256 指纹清单，以及纯净补丁 [bolt-icache-set-coloring.patch](./patch/bolt-icache-set-coloring.patch)。

在测试物理机上执行 `docker run --rm -e BLOCKS=3 -e JOBS=16 bolt-icache-coloring:latest` 完成全 8 负载端到端验收（完整日志见 [docker_verify.log](./results/logs/docker_verify.log)）：
- **Profile SHA-256 指纹校验、BOLT 优化与 8/8 ELF 机器码一致性核验全部通过**（`exec_equal` / `hot_delta` 与宿主机实验逐字节吻合）；
- **全部 8 负载容器内输出 SHA-256 与宿主机逐字节完全一致**（包括容器内 `clang-relocs` 编译 `sqlite3.c` 和 `zstd` 压缩 212 MiB `corpus.bin`）；
- 容器默认 `NO_PERF=1`（无须特权即可运行墙钟 + SHA-256 + ELF 校验，动态绑定容器可用首个 CPU），3 轮随机区组墙钟实测结果：
  - `bench_vm_dispatch`：`631.77 ms → 447.96 ms`（**`+29.09%`**，`NI=met`）；
  - `bench_pipeline_conflict`：`157.40 ms → 153.89 ms`（**`+2.23%`**，`NI=met`）；
  - `clang`：`18241.29 ms → 18246.51 ms`（`-0.03%`，95% CI `[-0.17%, +0.22%]`，`NI=met`）；
  - `lua`：`276.04 ms → 279.32 ms`（`-1.19%`，95% CI `[-1.19%, +1.50%]`，3 轮墙钟噪声）；
  - 4 个门控跳过负载（`sqlite3`、`zstd`、`bench_compute_tight`、`bench_dram_chase`）：`compare_elf.py` 均证明 100% 机器码与符号逐字节一致（`0 B` 改动），3 轮墙钟噪声分别为 `+0.68%`、`+0.49%`、`-0.23%`、`-0.58%`。

---

## 5. 局限性与未来工作

结合本轮重构与实测数据，本优化的明确局限与后续改进方向如下：

1. **真实大型工作集由容量缺失主导，静态聚合 Profile 存在阶段混叠**：在 `Clang-24`（热段 3.85 MiB，远超 32 KiB L1I）上，全运行周期聚合的静态 LBR Profile 将词法/语法分析、中端优化与后端指令选择等多个非同时执行阶段混叠在同一组直方图中（模型与 `CacheMetrics` 的 `eff-ways` 高达 `126–217`），导致优化仅能带来微弱持平（`+0.04%` cycles）；在 `Lua 5.4` 与 `SQLite3` 等已高度优化的小中等真实应用上，BOLT 默认布局的 L1I 缺失已低于 `0.1 MPKI`，进一步收益有限且易被运行期抖动掩盖。**未来方向**：结合时间分片（Time-Windowed）LBR 采样或调用图社区划分（Phase Detection），仅在同一执行阶段共存的子集内消除组冲突。
2. **启发式 DSB 代理权重与微架构次级效应权衡**：`bench_pipeline_conflict` 的消融显示，当 3% 填充预算饱和时，`color-nodsb`（`+4.15%`）反超 `color-hybrid`（`+2.11%`），尽管后者 MITE uops 降幅更大（`-57.7%` vs `-43.9%`）。这揭示了固定 `W_DSB_eff = W_DSB / 2` 与固定 `--dsb-weight=0.5` 尚未考虑单行实际指令密度（µop 估算）、分支窗口跨越（JCC erratum / 32B boundary）以及 BTB 组索引别名。**未来方向**：结合指令数估算每条 64 B 行的实际 DSB 路占用，并将 BTB 组别名纳入联合代价模型。
3. **超大二进制上的构建期重评估耗时**：在 228 MiB `clang-24` 上，精确全量重算使 `color-hybrid` 相比 `bolt-default` 增加 `+18.35 s`（+67.9%）重写时间。**未来方向**：在 Stage 1 页内局部交换中改为仅增量更新区间 `[I..J]` 涉及缓存行的 $M_1/M_2/\text{Heat}$ 与协同边，可将大模型搜索耗时降至线性级。
4. **单一大函数内部与跨架构扩展**：当前着色以函数为粒度，未对单个超过 4 KiB 的巨型解释器主循环（如 `luaV_execute`）内部热基本块之间插入着色填充；同时当前默认参数面向 Intel Ice Lake x86-64，未来可扩展至 AMD Zen 4/5 与 AArch64（含 4 B 定长指令 BTB 冲突建模）。
5. **容器内硬件 PMU 依赖宿主机内核匹配 `perf`**：Ubuntu `linux-tools` 的 `perf` 与宿主机内核版本强绑定，因此 Docker 镜像默认运行无特权墙钟 + SHA-256 + ELF 等价性复现（`NO_PERF=1`）；若需在容器内采集硬件 PMU，需显式挂载宿主机匹配版本的 `perf` 二进制并授予 `--privileged`（或 `--cap-add=PERFMON`）及 `-e NO_PERF=0`。
