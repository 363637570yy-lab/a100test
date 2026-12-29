# a100test — NVIDIA A100 (80GB / 40GB) 综合诊断与双栏 TUI 验卡工具

单文件、零侵入（纯只读探测 + CUDA 算力/显存/稳定性测试）的 **NVIDIA A100（GA100 80GB / 40GB）** Linux 验卡工具，带实时双栏终端仪表盘（TUI）并自动归档文本报告与 `summary.csv`。

## 功能一览（4 阶段流水线）

1. **Stage 1 · 硬件身份与底层核验**
   - `nvidia-smi` 基础信息：型号、SN、UUID、VBIOS、GSP、InfoROM、功耗墙、温控门限、PCIe 速率与 Replay 计数、驱动/CUDA/PyTorch/cuDNN 环境栈。
   - CUDA Driver API & NVDEC：SM 数量、计算能力、ECC 状态、NVDEC 硬件解码器数量与编解码支持探测（MPEG2 / H264 / HEVC / NVJPG / VP9）。
   - NVLink 驱动状态、MIG 开关与实例切分验证（测完自动关闭恢复）。
   - BAR0 `/dev/mem` 底层核验（需 root 且未开启内核 Lockdown）：DEVIDA/DEVIDB、NVLink / NVJPG / OFA 熔丝、GPC/FBP/SysPipe 活跃数、全活 FBPA ECC（`0x41`）与 L2/DRAM ECC 状态。
2. **Stage 2 · 多精度 Dense GEMM 基准（`N=8192`）**
   - 依次测试 `FP64`、`FP32`、`TF32`、`BF16`、`FP16`、`INT8` 吞吐与延迟，并校验数值有限性与 A100 算力门限。
3. **Stage 3 · 全容量 HBM2e 6-Pattern 显存校验**
   - 通过 `libcuda.so.1` 直接分配绝大部分可用显存，按 256 MiB 分块写入并回读比对 6 种 Pattern（`0xFFFFFFFF`、`0x00000000`、`0xAAAAAAAA`、`0x55555555`、`addr_unique`、`addr_unique_inv`），统计带宽与坏块数（严格要求 `0` 坏块）。
4. **Stage 4 · 定时满载烤机 + 测后 ECC / 内核审计**
   - 交替执行 `BF16` + `FP64` 矩阵乘及黄金矩阵精度一致性校验（默认 30 秒，可通过 `--burn` 调整），每秒刷新温度/功耗/频率/降频原因。
   - 结束后复核 Volatile/Aggregate Uncorrected ECC、Row Remapper 以及 `dmesg` 的 `Xid` / `AER` 错误，自动保存完整报告与汇总 CSV。

---

## 环境要求

- **操作系统**：Linux（依赖 `nvidia-smi`、`lspci`、`dmesg`、`/dev/mem`、`libcuda.so.1` 等，不支持 Windows）。
- **显卡**：NVIDIA A100 80GB / 40GB（GA100 架构）。
- **Python 依赖**：
  - 完整测试（Stage 1~4）：Python 3 + 支持 CUDA 的 `torch` + `numpy`。
  - 仅信息探测（`--info`）：纯 Python 3 标准库即可运行，无需 `torch` / `numpy`。

---

## 快速上手

### 方式一：直接运行（无需安装）

```bash
git clone https://github.com/363637570yy-lab/a100test.git
cd a100test

# 仅做快速硬件/BAR0/ECC 体检（~3秒，无需 PyTorch）
sudo python3 a100_verify_card.py --info

# 完整 4 阶段验卡（建议使用已装好 CUDA PyTorch + NumPy 的 Python）
sudo /path/to/venv/bin/python a100_verify_card.py
```

### 方式二：安装为全局命令 `a100test`

```bash
# 使用当前环境/系统默认 python3
sudo bash install.sh

# 或者指定包含 CUDA PyTorch + NumPy 的虚拟环境 Python（推荐）
sudo bash install.sh --python /path/to/venv/bin/python

# 安装后即可在任意目录执行
sudo a100test
```

---

## 常用参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--gpu N` | `0` | 指定待测 GPU 编号（多卡环境用） |
| `--burn SEC` | `30` | Stage 4 满载烤机时长（秒），设为 `0` 可跳过烤机 |
| `--info` | 关闭 | 仅运行 Stage 1 硬件身份/BAR0 核验（约 3 秒） |
| `--no-hbm` | 关闭 | 跳过 Stage 3 全容量 HBM2e 6-Pattern 显存校验 |
| `--no-mig` | 关闭 | 跳过 MIG 开关切换测试 |
| `--report-dir DIR` | `./a100-verify-reports` | TXT 报告与 `summary.csv` 归档目录 |
| `--plain` | 关闭 | 关闭实时刷新 TUI，仅在结束时打印完整面板（适合重定向日志） |
| `--no-color` | 关闭 | 关闭 ANSI 颜色 |
| `--width COLS` | 自动 | 手动指定面板宽度（最小 80） |
| `--tty` | 关闭 | 将实时双栏画面镜像输出到物理控制台（默认 `/dev/tty1`，可用 `--tty-dev` 修改） |
| `--off` | 关闭 | 若最终判定为 `ALL PASS`，3 秒后自动关机（流水线批量测卡用） |

### 常用示例

```bash
# 测第 2 张卡，烤机 120 秒，报告存到指定目录
sudo a100test --gpu 1 --burn 120 --report-dir /tmp/a100-reports

# 无 PyTorch 环境下快速验明正身
sudo a100test --info

# 非交互式日志记录
sudo a100test --plain --no-color | tee verify.log
```

---

## 注意事项

- **权限**：建议使用 `sudo` 运行。非 root 运行仍可执行 GEMM / HBM / Burn，但会自动跳过 BAR0 `/dev/mem`、MIG 切换和 `dmesg` 审计。
- **Secure Boot / Kernel Lockdown**：若宿主机启用了 Secure Boot，内核可能禁止读取 `/dev/mem`，此时 BAR0 项会自动显示 `BAR0 skip` 并跳过，不影响其余测试项目。
- **安全性**：本工具**不执行**任何 VBIOS/InfoROM/熔丝写入操作，也不会修改功耗墙或超频；MIG 测试完成后会自动恢复为关闭状态。

## License

MIT
