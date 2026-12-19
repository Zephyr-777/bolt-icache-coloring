# LLVM BOLT 缓存组冲突感知函数布局与着色优化 (`--icache-set-coloring`)

基于主线最新版 LLVM BOLT（`d7d073ce6c465a4260261006fe09275853c19b62`，2026-12-19）设计和实现的后链接指令前端优化 Pass：**`CacheSetColoring`（L1I & DSB 缓存组冲突感知的函数重排与预算着色优化）**。

## 核心问题与设计概览

主线 LLVM BOLT 的函数重排算法（`--reorder-functions=hfsort` / `cdsort`）仅建模 **4 KiB i-TLB 页局部性**与**一维字节距离**，未建模现代 x86-64 处理器的两级组相联前端冲突：

1. **L1I 指令缓存组冲突**：如 Intel Xeon Platinum 8380（Ice Lake-SP）的 L1I 为 32 KiB、8 路组相联、64 B 行（64 组，组索引周期 **4096 B**）。当多个热函数入口按 4 KiB 周期对齐堆叠时，即使热核远小于 32 KiB 也会产生严重冲突缺失。
2. **DSB（Decoded Stream Buffer / µop Cache）组冲突**：Ice Lake 的 DSB 为 32 组 × 8 路、64 B 窗口（索引周期 **2048 B**），密集 64 B 代码行可占用 2–3 路 DSB，采用经验有效路数代理 $W_{\text{DSB}}^{\text{eff}} = \max(1, \lfloor W_{\text{DSB}}/2 \rfloor) = 4$ 捕捉高代价的 DSB→MITE 回退压力。

本 Pass 插入于 `AlignerPass` 之后、`FinalizeFunctions` 之前，默认关闭（需显式 `--icache-set-coloring` 开启），**不改动任何指令编码、基本块 CFG、CFI、异常表或 DWARF 语义**：

- **精确基本块绝对偏移热行提取 + Inverse-Simpson 启发式过载模型**：先按函数实际流式偏移计算 `BlockSpan` 绝对地址再映射到缓存行并去重，以 $W_{\text{eff}}(s) = M_1[s]^2 / M_2[s]$（配浮点容差 $1+10^{-10}$）区分高频争用热核与低频温长尾，并利用前缀-后缀一阶/二阶矩线性可加性在 $O(S)$ 内完成循环移位筛选。
- **严格不变式保护的两阶段优化**：
  - **Stage 1（零膨胀页内交换 `swap`）**：限定同 4 KiB 页窗口，按**函数身份**严格保持起始/结束页不变、64 B 缓存行与函数自身对齐不变、下游函数偏移不变与热段 0 B 增长；
  - **Stage 2（刚性后缀平移着色填充 `pad` / `hybrid`）**：以 64 B 整数倍前置填充（受 `--icache-coloring-max-bloat-pct=3.0` 与单函数 512 B 上限约束）精确刚性平移后缀并校验 256 KiB L1 i-TLB 跨页调用权守卫。
- **全套安全门控与 ELF 逐字节零回归证明**：入口限定 `x86 + ELF + Relocs + Profile + 新热段 + 非插桩` 且自动跳过 10 项冲突布局/导出选项；对热段 $\le 2\text{ KiB}$（Gate 1）、冲突强度 $< 0.001$（Gate 2b）或未达 `--icache-coloring-min-gain-pct` 的配置自动跳过/回滚，并由 `compare_elf.py` 证明可执行节机器码与全部定义函数符号逐字节一致。
- **自定义几何 `CacheMetrics` 诊断输出**：修复非 `-g` 二进制下 `--print-cache-metrics` 缺失地址映射的问题，按用户几何参数输出真实发射地址的 L1I/DSB 冲突与 `eff-ways`（`--dsb-sets=0` 时省略 DSB 行并显式标注代理路数）。

## 核心实测摘要（Intel Xeon Platinum 8380，100.0% 零复用 6 事件 PMU）

基于 5–11 轮随机区组、10,000 次配对区组 Bootstrap 95% CI（非劣效阈值 `NI: CI_lo > -1.0%`）及全部 391 次运行 SHA-256 校验：

| 负载 | Cycles 降幅 vs BOLT 默认（95% 配对 CI） | L1I 缺失变化 | MITE uops 变化（DSB 交付占比） | 实际 ELF 热段增量 |
|---|---:|---:|---:|---:|
| **VM Dispatcher (24-op)** | **`+29.36%`** `[+29.28, +29.44]`（vs no-bolt `+24.34%`；vs L1I-only `+9.64 pp`） | **`-83.7%`** | **`-86.4%`** (31.3%→**92.7%**) | +1,920 B (+1.95%) |
| **Pipeline (20-stage)** | **`+2.11%`** `[+2.07, +2.17]`（vs no-bolt `+9.52%`；L1I-only `+4.15%`） | **`-5.7%`** | **`-57.7%`** (29.7%→**70.1%**) | +1,216 B (+2.96%) |
| **Lua 5.4 VM** | `+1.46%` `[-2.57, +6.73]`（墙钟 `+2.09%`，cycles 未显著） | `-5.0%` | **`-6.3%`** (92.1%→92.6%) | +512 B (+1.38%) |
| **SQLite3 Engine** | `-0.32%` `[-0.87, +0.37]`（NI✓，Gate 2b 跳过） | `+0.5%` | `+3.4%` (96.4%→96.3%) | **0 B（ELF 逐字节一致）** |
| **Clang-24 (228 MiB)** | **`+0.04%`** `[-0.10, +0.12]`（NI✓，墙钟 `+0.01%`，i-TLB `-0.7%`） | `+0.3%` | `+0.1%` (52.6%→52.6%) | +896 B (+0.022%) |
| **Zstd / Compute / DRAM（负例）** | `+1.20%` / `+0.00%` / `-0.16%`（均门控跳过） | 0 B 改动 | 0 B 改动 | **0 B（ELF 逐字节一致）** |

> 全量 `ninja check-bolt`（`Release + Assertions`）：**838 项中 547 Passed、290 Unsupported、1 Expectedly Failed、0 Failed**；4 个新增 lit 测试 **4/4 Passed**；`compare_elf.py` 全量 27 组对照 **27/27 通过**（11 组跳过/回滚配置 100% 机器码与符号逐字节一致）。

## 目录结构

```text
project3-bolt-icache-coloring/
├── patch/
│   └── bolt-icache-set-coloring.patch   # 基于最新主线 d7d073ce6c46 的纯净补丁（13 文件 +1695/-1）
├── benchmarks/                          # 机制验证与负面负载源码及 SQLite/Lua 基准脚本
│   ├── bench_vm_dispatch.c              # 24-opcode 虚拟机分发器（L1I + DSB 4KB 周期冲突）
│   ├── bench_pipeline_conflict.c        # 20-stage 流水线（2KB DSB 周期冲突）
│   ├── bench_compute_tight.c            # 紧凑计算循环（负例：Gate 1 <2KB 跳过）
│   ├── bench_dram_chase.c               # 64MB 随机指针追踪（负例：Gate 1 跳过）
│   ├── sqlite_bench.sql                 # SQLite3 关系查询/连接/聚合负载
│   └── lua_bench.lua                    # Lua 5.4 AST/字符串/协程负载
├── scripts/
│   ├── server_master.sh                 # 宿主机全流程脚本（Phase 1 构建测试 → Phase 2-5 实验）
│   ├── matrix.py                        # 宿主机与 Docker 共用的统一 8 负载实验矩阵驱动
│   ├── compare_elf.py                   # ELF64 可执行节机器码/符号/顺序/__hot_* 逐字节核验工具
│   ├── run_bench.py                     # 随机区组 + 6 事件 PMU + 10k 配对 Bootstrap + SHA-256 评测
│   ├── test_bench.py                    # 评测与统计框架离线单元测试（12/12 通过）
│   ├── parse_bolt_metrics.py            # BOLT 日志与自定义几何 CacheMetrics 解析器
│   └── plot_figures.py                  # 纯标准库 SVG 实验图表生成脚本
├── docker/
│   ├── Dockerfile                       # 全 8 负载可复现 Docker 镜像构建文件
│   ├── docker-reproduce.sh              # 容器入口脚本（调用统一 matrix.py --docker）
│   └── build_docker_on_server.sh        # 服务器端镜像构建、8 负载验收与导出脚本（产出 339 MiB 镜像包）
├── figures/                             # 3 张 SVG 实验对比与消融图
├── results/                             # 新鲜 v4 原始轮次 CSV、汇总 JSON、ELF 核验与完整日志
├── DESIGN_DOC.md                        # 完整设计文档（问题描述/优化设计/实现细节/实验验证/局限性）
└── README.md
```

## 新增 BOLT 命令行选项

| 选项 | 默认值 | 说明 |
|---|---|---|
| `--icache-set-coloring` | `false` | 启用 L1I & DSB 缓存组冲突感知函数布局与着色优化 |
| `--icache-coloring-mode=<swap\|pad\|hybrid>` | `hybrid` | 缓解策略：`swap`（零膨胀页内交换）、`pad`（仅着色填充）、`hybrid`（混合） |
| `--icache-sets=<uint>` | `64` | L1I 缓存组数（1–256，默认 32 KiB / 8-way / 64 B） |
| `--icache-ways=<uint>` | `8` | L1I 组相联度 |
| `--icache-line-size=<uint>` | `64` | 缓存行大小（2 的幂，至多 4096 B） |
| `--dsb-sets=<uint>` | `32` | DSB（µop Cache）组数（0–256；`0` 关闭 DSB 建模与诊断） |
| `--dsb-ways=<uint>` | `8` | DSB 硬件相联度（内部以 `max(1, ways/2)` 作为有效路数代理） |
| `--dsb-weight=<double>` | `0.5` | DSB 冲突相对 L1I 冲突的权重 |
| `--icache-coloring-max-bloat-pct=<double>` | `3.0` | 允许的热段最大填充膨胀上限（%） |
| `--icache-coloring-max-pad-bytes=<uint>` | `512` | 单函数最大着色填充字节数 |
| `--icache-coloring-window=<uint>` | `8` | 同 4 KiB 页内局部交换搜索窗口大小 |
| `--icache-coloring-min-gain-pct=<double>` | `1.0` | 提交优化所需的最小相对冲突降幅（%） |
| `--icache-coloring-sibling-weight=<double>` | `0.25` | 2-hop 同调用者兄弟协同执行边权重 |
| `--print-icache-coloring` | `false` | 输出详细冲突分项统计（隐藏调试选项） |

## 快速复现

### 1. 应用补丁、编译并运行全量回归测试

```bash
git checkout d7d073ce6c465a4260261006fe09275853c19b62
git apply project3-bolt-icache-coloring/patch/bolt-icache-set-coloring.patch
cmake -G Ninja -S llvm -B build \
  -DLLVM_ENABLE_PROJECTS="bolt;clang;lld" \
  -DLLVM_TARGETS_TO_BUILD="X86" \
  -DCMAKE_BUILD_TYPE=Release \
  -DLLVM_ENABLE_ASSERTIONS=ON
ninja -C build llvm-bolt merge-fdata bolt_rt
ninja -C build check-bolt
```

### 2. 使用 Docker 镜像一键复现（全 8 负载，含 Clang-24 与 ELF 一致性校验）

```bash
# 从 GitHub Release v1.0 一键下载预构建镜像包（339 MiB，Image ID: 68244ce11fb6）与校验文件：
curl -LO https://github.com/Zephyr-777/bolt-icache-coloring/releases/download/v1.0/bolt-icache-coloring-docker.tar.gz
curl -LO https://github.com/Zephyr-777/bolt-icache-coloring/releases/download/v1.0/SHA256SUMS.txt
sha256sum -c SHA256SUMS.txt --ignore-missing
# 预期 SHA-256: 296eef1326102478f24c3575bc2ffcc039e3630b3a18f757566bfece930d97d8

# 导入镜像（339 MiB）
docker load < bolt-icache-coloring-docker.tar.gz

# 一键运行全部 8 负载（默认 5 轮随机区组、墙钟 + SHA-256 + ELF 机器码逐字节校验，约 3–5 分钟）
docker run --rm bolt-icache-coloring:latest

# 快速验证（3 轮，自定义线程数）或指定子集/全量消融：
docker run --rm -e BLOCKS=3 -e JOBS=8 bolt-icache-coloring:latest
docker run --rm -e WORKLOADS="bench_vm_dispatch bench_pipeline_conflict lua sqlite3 zstd" -e BLOCKS=3 bolt-icache-coloring:latest
docker run --rm -e FULL=1 -e WORKLOADS="bench_vm_dispatch bench_pipeline_conflict" -e BLOCKS=5 bolt-icache-coloring:latest

# 将结果持久输出到宿主机目录：
docker run --rm -v "$PWD/docker-out:/out" bolt-icache-coloring:latest /out

# 可选：在 Linux 物理机容器内同时采集硬件 PMU（需同时挂载与宿主机内核匹配的 perf 并授权限）：
docker run --rm --privileged \
  -v "/usr/lib/linux-tools-$(uname -r)/perf:/usr/local/bin/perf:ro" \
  -e NO_PERF=0 bolt-icache-coloring:latest
```
