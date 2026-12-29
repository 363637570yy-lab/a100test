#!/usr/bin/env python3
"""Enterprise A100 (80GB / 40GB) comprehensive diagnostic & live dual-panel TUI verifier."""
import argparse
import csv
import ctypes
import datetime as dt
import fcntl
import mmap
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import termios
import time

CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT = 16
CU_DEVICE_ATTRIBUTE_ECC_ENABLED = 32
CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR = 75
CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR = 76

CHUNK_MB = 256
CHUNK_BYTES = CHUNK_MB * 1024 * 1024
CHUNK_WORDS = CHUNK_BYTES // 4

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

CODEC_PROBES = [
    ("MPEG2", 0),
    ("H264", 4),
    ("HEVC", 8),
    ("NVJPG", 9),
    ("VP9", 10),
]

THROTTLE_BITS = [
    (0x00000001, "Idle"),
    (0x00000002, "AppClk"),
    (0x00000004, "SwPwrCap"),
    (0x00000008, "HwSlow"),
    (0x00000010, "SyncBoost"),
    (0x00000020, "SwTherm"),
    (0x00000040, "HwTherm"),
    (0x00000080, "PwrBrake"),
    (0x00000100, "Display"),
]

# ANSI style tokens
RST = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
CYN = "\x1b[36m"
BCYN = "\x1b[1;36m"
GRN = "\x1b[32m"
BGRN = "\x1b[1;32m"
YEL = "\x1b[33m"
BYEL = "\x1b[1;33m"
RED = "\x1b[31m"
BRED = "\x1b[1;31m"
WHT = "\x1b[37m"
BWHT = "\x1b[1;37m"
GRY = "\x1b[90m"
BLU = "\x1b[34m"
BBLU = "\x1b[1;34m"


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def vis_len(text: str) -> int:
    return len(strip_ansi(text))


def fit_ansi(text: str, width: int, align: str = "left") -> str:
    """Truncate or pad an ANSI-colored string to an exact visible width (ASCII + box/block chars)."""
    if width <= 0:
        return ""
    out = []
    seen = 0
    i = 0
    n = len(text)
    has_ansi = False
    while i < n and seen < width:
        m = ANSI_RE.match(text, i)
        if m:
            out.append(m.group(0))
            has_ansi = True
            i = m.end()
            continue
        out.append(text[i])
        seen += 1
        i += 1
    if has_ansi:
        out.append(RST)
    result = "".join(out)
    pad = width - seen
    if pad > 0:
        if align == "right":
            return (" " * pad) + result
        if align == "center":
            lp = pad // 2
            return (" " * lp) + result + (" " * (pad - lp))
        return result + (" " * pad)
    return result


def colorize(enabled: bool, code: str, text: str) -> str:
    return f"{code}{text}{RST}" if enabled else text


def gauge_bar(ratio: float, width: int, fill_code: str, color_on: bool) -> str:
    r = max(0.0, min(1.0, float(ratio)))
    filled = int(round(r * width))
    empty = max(0, width - filled)
    f_str = colorize(color_on, fill_code, "#" * 0 + ("\u2588" * filled))
    e_str = colorize(color_on, GRY, "\u2591" * empty)
    return f"[{f_str}{e_str}]"


def kv_line(key: str, val: str, width: int, key_w: int = 13, color_on: bool = True) -> str:
    k_txt = colorize(color_on, CYN, f"{key:<{key_w}}")
    sep = colorize(color_on, GRY, ": ")
    return fit_ansi(f"{k_txt}{sep}{val}", width)


def badge(state: str, color_on: bool) -> str:
    st = state.upper()
    if st in ("PASS", "OK", "DONE"):
        lbl = f"[{st:^4s}]" if len(st) <= 4 else f"[{st}]"
        return colorize(color_on, BGRN, lbl)
    if st in ("RUN", "RUNNING"):
        return colorize(color_on, BYEL, "[RUN ]")
    if st in ("FAIL", "ERR"):
        return colorize(color_on, BRED, "[FAIL]")
    if st in ("SKIP", "SKIPPED"):
        return colorize(color_on, GRY, "[SKIP]")
    if st in ("WARN",):
        return colorize(color_on, BYEL, "[WARN]")
    return colorize(color_on, GRY, "[WAIT]")


def make_box(title: str, rows: list, panel_w: int, color_on: bool, border_code: str = CYN, title_code: str = BWHT) -> list:
    """Build a box of exact width panel_w and height len(rows) + 2."""
    inner_w = panel_w - 4
    t_str = f" {title} " if title else ""
    t_vis = vis_len(t_str)
    if t_vis > panel_w - 4:
        t_str = t_str[: max(0, panel_w - 7)] + "... "
        t_vis = vis_len(t_str)
    rem = max(0, panel_w - 3 - t_vis)
    top = (
        colorize(color_on, border_code, "\u250c\u2500")
        + colorize(color_on, title_code, t_str)
        + colorize(color_on, border_code, ("\u2500" * rem) + "\u2510")
    )
    bot = colorize(color_on, border_code, "\u2514" + ("\u2500" * (panel_w - 2)) + "\u2518")
    out = [top]
    for r in rows:
        if isinstance(r, tuple) and r[0] == "__SEP__":
            lbl = f" {r[1]} "
            lv = vis_len(lbl)
            s_rem = max(0, panel_w - 3 - lv)
            line = (
                colorize(color_on, border_code, "\u251c\u2500")
                + colorize(color_on, BYEL, lbl)
                + colorize(color_on, border_code, ("\u2500" * s_rem) + "\u2524")
            )
            out.append(line)
        else:
            out.append(
                colorize(color_on, border_code, "\u2502 ")
                + fit_ansi(str(r), inner_w)
                + colorize(color_on, border_code, " \u2502")
            )
    out.append(bot)
    return out


def make_banner(rows: list, total_w: int, color_on: bool, border_code: str = BCYN) -> list:
    inner_w = total_w - 4
    top = colorize(color_on, border_code, "\u2554" + ("\u2550" * (total_w - 2)) + "\u2557")
    bot = colorize(color_on, border_code, "\u255a" + ("\u2550" * (total_w - 2)) + "\u255d")
    out = [top]
    for r in rows:
        out.append(
            colorize(color_on, border_code, "\u2551 ")
            + fit_ansi(r, inner_w)
            + colorize(color_on, border_code, " \u2551")
        )
    out.append(bot)
    return out


def get_fd_winsize(fd: int):
    try:
        packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
        rows, cols, _, _ = struct.unpack("HHHH", packed)
        if cols >= 40 and rows >= 15:
            return cols, rows
    except Exception:
        pass
    return None


def decode_throttle(mask_str: str) -> str:
    s = (mask_str or "").strip()
    if not s or s.upper() in ("N/A", "[N/A]", "NONE", "0X0", "0X0000000000000000"):
        return "None"
    try:
        val = int(s, 16)
    except ValueError:
        return s
    if val == 0:
        return "None"
    names = [lbl for bit, lbl in THROTTLE_BITS if val & bit]
    if not names:
        return s
    return ",".join(names[:3])


def parse_float(val: str, default: float = 0.0) -> float:
    m = re.search(r"[-+]?\d+(?:\.\d+)?", str(val or ""))
    return float(m.group(0)) if m else default


def popcount(x: int) -> int:
    return bin(x).count("1")


class DashboardState:
    def __init__(self, burn_sec: int, report_dir: str = "./a100-verify-reports"):
        self.start_ts = time.monotonic()
        self.start_wall = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.hostname = socket.gethostname()
        self.status = "RUNNING"
        self.burn_sec = burn_sec
        self.overall_pct = 0.0
        self.active_task = "Initializing hardware probes..."

        self.smi = {}
        self.smi_q = {}
        self.sys_info = {}
        self.cuda_info = {}
        self.bar0 = {}
        self.nvlink = {}
        self.subsys = "N/A"
        self.bar1 = "N/A"
        self.bdf = "N/A"
        self.mig_str = "PENDING"
        self.mig_ok = True
        self.xid_str = "PENDING"
        self.xid_ok = True
        self.post_smi = {}
        self.post_remap = {}

        # Live telemetry
        self.live_gpu_temp = 0.0
        self.live_mem_temp = 0.0
        self.live_pwr = 0.0
        self.live_sm_clk = 0.0
        self.live_sm_max = 1410.0
        self.live_mem_clk = 0.0
        self.live_mem_max = 1512.0
        self.live_pstate = "P0"
        self.live_throttle = "None"
        self.live_pwr_cap = 300.0
        self.live_slow_temp = 89.0
        self.live_shut_temp = 92.0

        # Pipeline stages: [state, duration_sec]
        self.stages = {
            "1": ["WAIT", None],
            "2": ["WAIT", None],
            "3": ["WAIT", None],
            "4": ["WAIT", None],
        }

        # GEMM rows
        self.gemm_order = ["FP64", "FP32", "TF32", "BF16", "FP16", "INT8"]
        self.gemm_scale = {"FP64": 22.0, "FP32": 25.0, "TF32": 150.0, "BF16": 280.0, "FP16": 280.0, "INT8": 460.0}
        self.gemm = {k: {"state": "WAIT", "rate": 0.0, "ms": 0.0, "unit": "TOPS" if k == "INT8" else "TFLOPS"} for k in self.gemm_order}
        self.gemm_gate = ("WAIT", "Pending...")

        # HBM rows
        self.hbm_order = [
            "all_ones_0xFFFFFFFF",
            "all_zero_0x00000000",
            "alt_0xAAAAAAAA",
            "alt_0x55555555",
            "addr_unique",
            "addr_unique_inv",
        ]
        self.hbm_alloc = "Pending..."
        self.hbm_avg_bw = 0.0
        self.hbm_bad_total = 0
        self.hbm = {k: {"state": "WAIT", "write_bw": 0.0, "dtoh_bw": 0.0, "bad": 0} for k in self.hbm_order}
        self.hbm_gate = ("WAIT", "Pending...")

        # Burn
        self.burn_elapsed = 0.0
        self.burn_iters = 0
        self.burn_max_g = 0.0
        self.burn_max_m = 0.0
        self.burn_max_p = 0.0
        self.burn_err = 0
        self.burn_bf16 = 0.0
        self.burn_fp64 = 0.0
        self.burn_ecc_u = "0"
        self.burn_gate = ("WAIT", "Pending...")

        self.report_dir = report_dir
        self.report_path = ""
        self.events = []

    def add_event(self, msg: str) -> None:
        stamp = dt.datetime.now().strftime("%H:%M:%S")
        self.events.append(f"{stamp} {msg}")
        if len(self.events) > 20:
            self.events = self.events[-20:]

    def elapsed_str(self) -> str:
        s = int(time.monotonic() - self.start_ts)
        return f"{s // 60:02d}:{s % 60:02d}"


def render_dashboard(st: DashboardState, total_w: int, color_on: bool) -> list:
    """Render complete banner + dual-panel (or stacked if narrow) + footer."""
    dual = total_w >= 116
    if dual:
        left_w = (total_w - 2) // 2
        right_w = total_w - 2 - left_w
    else:
        left_w = total_w
        right_w = total_w

    liw = left_w - 4
    riw = right_w - 4
    kw_l = 12 if left_w >= 72 else 10

    # Status pill & verdict colors
    st_up = st.status.upper()
    if "ALL PASS" in st_up or "PASS (" in st_up:
        top_border = BGRN
        top_pill = colorize(color_on, BGRN, f"[ {st_up} ]")
    elif "FAIL" in st_up:
        top_border = BRED
        top_pill = colorize(color_on, BRED, f"[ {st_up} ]")
    else:
        top_border = BCYN
        top_pill = colorize(color_on, BYEL, f"[ {st_up} ]")

    # Banner
    model_short = st.smi.get("name", "Probing GPU...")
    sn_short = st.smi.get("serial", "...")
    title_l = colorize(color_on, BWHT, "NVIDIA A100 ENTERPRISE DIAGNOSTIC CONSOLE")
    meta_r = f"Host: {st.hostname}  |  Time: {st.elapsed_str()}  {top_pill}"
    gap = max(1, (total_w - 4) - vis_len(title_l) - vis_len(meta_r))
    banner_line = title_l + (" " * gap) + meta_r
    banner = make_banner([banner_line], total_w, color_on, border_code=top_border)

    # ---------------- LEFT PANEL (34 rows total) ----------------
    # Box 1: Hardware Identity & Silicon (12 rows = 10 content)
    arch = st.smi_q.get("Product Architecture", "Ampere")
    uuid_s = st.smi.get("uuid", "N/A")
    uuid_short = uuid_s if left_w >= 82 else (uuid_s[:22] + "..")
    board_pn = st.smi_q.get("Board Part Number", "N/A")
    gpu_pn = st.smi_q.get("GPU Part Number", "N/A")
    sm = st.cuda_info.get("sm", 0)
    cc = st.cuda_info.get("cc", "N/A")
    gpc_s = f"{st.bar0['gpc_active']}/8" if "gpc_active" in st.bar0 else "N/A"
    fbp_s = f"{st.bar0['fbp_active']}/12" if "fbp_active" in st.bar0 else "N/A"
    vram_s = st.smi.get("memory.total", "N/A")
    cuda_vram = f"{st.cuda_info.get('cuda_vram_mib', 0):.0f}M" if st.cuda_info else "N/A"
    vbios = st.smi.get("vbios_version", "N/A")
    drv = st.smi.get("driver_version", "N/A")
    ifr = st.smi_q.get("inforom", {})
    ifr_s = f"IMG={ifr.get('Image Version','N/A')} OEM={ifr.get('OEM Object','N/A')} ECC={ifr.get('ECC Object','N/A')}"
    if left_w >= 84 and "Power Management Object" in ifr:
        ifr_s += f" PWR={ifr['Power Management Object']}"
    p_cur = st.smi.get("power.limit", "N/A")
    p_def = st.smi_q.get("Default Power Limit", "N/A")
    p_min = st.smi_q.get("Min Power Limit", "N/A")
    p_max = st.smi_q.get("Max Power Limit", "N/A")
    pwr_str = f"{p_cur} (Def {p_def}, {p_min}-{p_max})"
    t_slow = st.smi_q.get("GPU Slowdown Temp", "89 C")
    t_shut = st.smi_q.get("GPU Shutdown Temp", "92 C")

    b1_rows = [
        kv_line("Model/Arch", f"{colorize(color_on, BYEL, model_short)} ({arch})", liw, kw_l, color_on),
        kv_line("Serial/UUID", f"{colorize(color_on, BGRN, sn_short)} | {uuid_short}", liw, kw_l, color_on),
        kv_line("Bus/Subsys", f"{st.bdf} | {st.subsys}", liw, kw_l, color_on),
        kv_line("Part No.", f"Board {board_pn} | GPU {gpu_pn}", liw, kw_l, color_on),
        kv_line("SM/TPC/Die", f"{colorize(color_on, BGRN, f'{sm} SM')} ({sm//2} TPC) | GPC {gpc_s} | FBP {fbp_s} | CC {cc}", liw, kw_l, color_on),
        kv_line("VRAM/BAR1", f"{vram_s} (CUDA {cuda_vram}) | BAR1={colorize(color_on, BCYN, st.bar1)}", liw, kw_l, color_on),
        kv_line("VBIOS / FW", f"{vbios} | GSP {st.smi_q.get('GSP Firmware Version', 'N/A')}", liw, kw_l, color_on),
        kv_line("InfoROM", ifr_s, liw, kw_l, color_on),
        kv_line("Power Cap", pwr_str, liw, kw_l, color_on),
        kv_line("Therm Limit", f"Slowdown {t_slow} | Shutdown {t_shut}", liw, kw_l, color_on),
    ]
    box_l1 = make_box("HARDWARE IDENTITY & SILICON", b1_rows, left_w, color_on, CYN, BWHT)

    # Box 1b: Driver, CUDA & System Stack (6 rows = 4 content)
    kmd_ver = st.smi_q.get("KMD Version", "N/A")
    if kmd_ver == "N/A":
        kmd_ver = st.smi_q.get("Driver Version", drv)
    gsp_ver = st.smi_q.get("GSP Firmware Version", "N/A")
    mod_lic = st.sys_info.get("mod_license", "N/A")
    mod_kind = st.sys_info.get("mod_kind", "")
    drv_tag = f"{kmd_ver} ({mod_kind} / {mod_lic})" if mod_kind else f"{kmd_ver} ({mod_lic})"
    cuda_umd = st.smi_q.get("CUDA UMD Version", "N/A")
    if cuda_umd == "N/A":
        cuda_umd = st.smi_q.get("CUDA Version", "N/A")
    torch_ver = st.sys_info.get("torch_ver", "N/A")
    cudnn_ver = st.sys_info.get("cudnn_ver", "N/A")
    pm_s = st.smi_q.get("Persistence Mode", "N/A")
    cm_s = st.smi_q.get("Compute Mode", "N/A")
    disp_s = st.smi_q.get("Display Active", "N/A")
    os_s = st.sys_info.get("os_pretty", "N/A")
    kern_s = st.sys_info.get("kernel", "N/A")

    b1b_rows = [
        kv_line("NVIDIA Drv", f"{colorize(color_on, BGRN, drv_tag)} | GSP {gsp_ver}", liw, kw_l, color_on),
        kv_line("CUDA Stack", f"UMD {cuda_umd} | PyTorch {torch_ver} | cuDNN {cudnn_ver}", liw, kw_l, color_on),
        kv_line("GPU Modes", f"Persistence={pm_s} | Compute={cm_s} | Display={disp_s}", liw, kw_l, color_on),
        kv_line("OS / Kernel", f"{os_s} | Linux {kern_s}", liw, kw_l, color_on),
    ]
    box_l1b = make_box("DRIVER | CUDA | SYSTEM ENVIRONMENT", b1b_rows, left_w, color_on, CYN, BWHT)

    # Box 2: Interconnect, NVLink, Virtualization & Media (9 rows = 7 content)
    pcie_cur = f"Gen{st.smi.get('pcie.link.gen.current','?')}x{st.smi.get('pcie.link.width.current','?')}"
    pcie_max = f"Gen{st.smi.get('pcie.link.gen.max','?')}x{st.smi.get('pcie.link.width.max','?')}"
    pcie_ok = st.smi.get("pcie.link.gen.current") == st.smi.get("pcie.link.gen.max")
    pcie_col = BGRN if pcie_ok else BYEL
    rep = st.smi_q.get("Replays Since Reset", "N/A")
    roll = st.smi_q.get("Replay Number Rollovers", "N/A")
    tx = st.smi_q.get("Tx Throughput", "N/A")
    rx = st.smi_q.get("Rx Throughput", "N/A")

    nvl_drv = st.nvlink.get("driver_summary", "Probing...")
    if "ENABLED" in st.bar0.get("nvlink_text", ""):
        nvl_fuse = colorize(color_on, BGRN, st.bar0["nvlink_text"])
    elif st.bar0.get("nvlink_text"):
        nvl_fuse = colorize(color_on, BYEL, st.bar0["nvlink_text"])
    else:
        nvl_fuse = st.bar0.get("error", "Pending...")

    ids_s = st.bar0.get("ids_text", st.bar0.get("error", "Pending..."))
    media_s = st.cuda_info.get("media_summary", "Pending...")
    if st.bar0.get("media_fuse"):
        media_s = f"{media_s} | {st.bar0['media_fuse']}"
    mig_col = BGRN if st.mig_ok and ("8/8" in st.mig_str or "7/7" in st.mig_str) else (GRY if "SKIP" in st.mig_str else BRED)

    b2_rows = [
        kv_line("PCIe Link", f"{colorize(color_on, pcie_col, pcie_cur)} (Max {pcie_max})", liw, kw_l, color_on),
        kv_line("PCIe Health", f"Replays={rep} Rollover={roll} | Tx/Rx={tx}/{rx}", liw, kw_l, color_on),
        kv_line("NVLink Drv", nvl_drv, liw, kw_l, color_on),
        kv_line("NVLink Fuse", nvl_fuse, liw, kw_l, color_on),
        kv_line("SR-IOV/IDs", ids_s, liw, kw_l, color_on),
        kv_line("Media", media_s, liw, kw_l, color_on),
        kv_line("MIG Mode", colorize(color_on, mig_col, st.mig_str), liw, kw_l, color_on),
    ]
    box_l2 = make_box("INTERCONNECT | NVLINK | VIRT | MEDIA", b2_rows, left_w, color_on, CYN, BWHT)

    # Box 3: ECC, Remapper, BAR0 & Live Telemetry (13 rows = 11 content)
    ecc_src = st.post_smi if st.post_smi else st.smi
    rem_src = st.post_remap if st.post_remap else st.smi_q.get("remapper", {})
    ecc_mode = ecc_src.get("ecc.mode.current", "N/A")
    ecc_cu = st.cuda_info.get("ecc_enabled", 0)
    ecc_m_col = BGRN if ecc_mode == "Enabled" and ecc_cu == 1 else BRED
    v_unc = ecc_src.get("ecc.errors.uncorrected.volatile.total", "N/A")
    a_unc = ecc_src.get("ecc.errors.uncorrected.aggregate.total", "N/A")
    a_cor = ecc_src.get("ecc.errors.corrected.aggregate.total", "N/A")
    ecc_e_col = BGRN if (v_unc == "0" and a_unc == "0") else BRED
    rm_s = f"Max={rem_src.get('Max','N/A')} | Corr={rem_src.get('Correctable Error','N/A')} Unc={rem_src.get('Uncorrectable Error','N/A')} Fail={rem_src.get('Failure','N/A')}"

    bar0_ecc = st.bar0.get("ecc_text", st.bar0.get("error", "Pending..."))
    bar0_sil = st.bar0.get("silicon_text", st.bar0.get("error", "Pending..."))
    xid_col = BGRN if st.xid_ok and "0 Xid" in st.xid_str else (GRY if "SKIP" in st.xid_str else BRED)

    bar_w = 18 if left_w >= 76 else 12
    gt_ratio = st.live_gpu_temp / max(1.0, st.live_shut_temp)
    gt_col = BGRN if st.live_gpu_temp < 70 else (BYEL if st.live_gpu_temp < 82 else BRED)
    mt_ratio = st.live_mem_temp / max(1.0, st.live_shut_temp)
    mt_col = BGRN if st.live_mem_temp < 75 else (BYEL if st.live_mem_temp < 86 else BRED)
    pw_ratio = st.live_pwr / max(1.0, st.live_pwr_cap)
    pw_col = BCYN if pw_ratio < 0.75 else (BYEL if pw_ratio < 0.96 else BRED)
    clk_str = f"SM {st.live_sm_clk:.0f}/{st.live_sm_max:.0f}M | Mem {st.live_mem_clk:.0f}M | {st.live_pstate} | Thr:{st.live_throttle}"

    b3_rows = [
        kv_line("ECC Mode", f"{colorize(color_on, ecc_m_col, ecc_mode)} (CUDA={ecc_cu})", liw, kw_l, color_on),
        kv_line("ECC Errors", colorize(color_on, ecc_e_col, f"VolUnc={v_unc} | AggUnc={a_unc} | AggCor={a_cor}"), liw, kw_l, color_on),
        kv_line("Remapper", rm_s, liw, kw_l, color_on),
        kv_line("BAR0 ECC", bar0_ecc, liw, kw_l, color_on),
        kv_line("BAR0 Core", bar0_sil, liw, kw_l, color_on),
        kv_line("Kernel Log", colorize(color_on, xid_col, f"dmesg: {st.xid_str}"), liw, kw_l, color_on),
        ("__SEP__", "LIVE TELEMETRY"),
        kv_line("GPU Temp", f"{gauge_bar(gt_ratio, bar_w, gt_col, color_on)} {st.live_gpu_temp:5.1f} C / {st.live_shut_temp:.0f} C", liw, kw_l, color_on),
        kv_line("HBM Temp", f"{gauge_bar(mt_ratio, bar_w, mt_col, color_on)} {st.live_mem_temp:5.1f} C / {st.live_shut_temp:.0f} C", liw, kw_l, color_on),
        kv_line("Power Draw", f"{gauge_bar(pw_ratio, bar_w, pw_col, color_on)} {st.live_pwr:5.1f} W / {st.live_pwr_cap:.0f} W", liw, kw_l, color_on),
        kv_line("Clocks", clk_str, liw, kw_l, color_on),
    ]
    box_l3 = make_box("ECC | REMAPPER | BAR0 & LIVE TELEMETRY", b3_rows, left_w, color_on, CYN, BWHT)
    left_lines = box_l1 + box_l1b + box_l2 + box_l3

    # ---------------- RIGHT PANEL (34 rows total) ----------------
    # Box 1: Execution Pipeline (8 rows = 6 content)
    prog_bar_w = max(14, min(38, riw - 20))
    pct_int = int(round(max(0.0, min(100.0, st.overall_pct))))
    stage_labels = [
        ("1", "[1/4] Identity, NVLink & BAR0"),
        ("2", "[2/4] Multi-Precision GEMM (N=8192)"),
        ("3", "[3/4] Full HBM2e 6-Pattern Verify"),
        ("4", f"[4/4] Timed Stability Burn ({st.burn_sec}s)"),
    ]
    r1_rows = [
        f"Progress: {gauge_bar(st.overall_pct / 100.0, prog_bar_w, BGRN if pct_int >= 100 else BCYN, color_on)} {pct_int:3d}%"
    ]
    for sid, slbl in stage_labels:
        sst, sdur = st.stages[sid]
        dur_s = f"{sdur:5.1f}s" if sdur is not None else "   -- "
        bdg = badge(sst, color_on)
        pad_lbl = max(1, riw - vis_len(slbl) - vis_len(dur_s) - vis_len(bdg) - 1)
        r1_rows.append(f"{slbl}{' ' * pad_lbl}{dur_s} {bdg}")
    r1_rows.append(colorize(color_on, BYEL, f"Active: {st.active_task}"))
    box_r1 = make_box("EXECUTION PIPELINE", r1_rows, right_w, color_on, CYN, BWHT)

    # Box 2: Operator Benchmarks (9 rows = 7 content)
    gb_w = 18 if right_w >= 76 else 10
    r2_rows = []
    for k in st.gemm_order:
        g = st.gemm[k]
        g_st = g["state"]
        ratio = g["rate"] / st.gemm_scale[k] if g["rate"] > 0 else 0.0
        b_col = BGRN if g_st in ("PASS", "OK") else (BCYN if g_st == "RUN" else GRY)
        unit_s = "TF" if g["unit"] == "TFLOPS" else "TO"
        val_s = f"{g['rate']:6.2f}{unit_s} {g['ms']:6.2f}ms" if g["rate"] > 0 else "   ---.--     ---.--"
        line = f"{k:<4s} {gauge_bar(ratio, gb_w, b_col, color_on)} {val_s} {badge(g_st, color_on)}"
        r2_rows.append(line)
    gg_st, gg_txt = st.gemm_gate
    r2_rows.append(f"Gate: {badge(gg_st, color_on)} {gg_txt}")
    box_r2 = make_box("OPERATOR BENCHMARKS (N=8192 DENSE GEMM)", r2_rows, right_w, color_on, CYN, BWHT)

    # Box 3: HBM2e Full-Capacity 6-Pattern Verify (10 rows = 8 content)
    r3_rows = [
        f"Alloc: {st.hbm_alloc}" + (f" | Avg Write: {st.hbm_avg_bw:7.2f} GB/s" if st.hbm_avg_bw > 0 else "")
    ]
    pat_w = 19 if right_w >= 76 else 14
    for p in st.hbm_order:
        h = st.hbm[p]
        h_st = h["state"]
        p_disp = p if len(p) <= pat_w else p[:pat_w]
        if h_st in ("PASS", "OK", "FAIL"):
            bad_cnt = h["bad"]
            bad_col = BGRN if bad_cnt == 0 else BRED
            stats = f"W={h['write_bw']:6.1f} R={h['dtoh_bw']:5.1f} {colorize(color_on, bad_col, f'B={bad_cnt}')}"
        elif h_st == "RUN":
            stats = colorize(color_on, BYEL, "testing pattern...")
        else:
            stats = colorize(color_on, GRY, "waiting...")
        r3_rows.append(f"{p_disp:<{pat_w}s} {stats} {badge(h_st, color_on)}")
    hg_st, hg_txt = st.hbm_gate
    r3_rows.append(f"Gate: {badge(hg_st, color_on)} {hg_txt}")
    box_r3 = make_box("HBM2e FULL-CAPACITY 6-PATTERN VERIFY", r3_rows, right_w, color_on, CYN, BWHT)

    # Box 4: Timed Stability Burn & Live Event Log (13 rows = 11 content)
    burn_bw = 14 if right_w >= 76 else 8
    b_ratio = (st.burn_elapsed / st.burn_sec) if st.burn_sec > 0 else (1.0 if st.burn_gate[0] in ("PASS", "SKIP") else 0.0)
    b_col = BGRN if st.burn_gate[0] == "PASS" else (BRED if st.burn_gate[0] == "FAIL" else BYEL)
    if st.burn_sec > 0:
        b_hdr = f"{gauge_bar(b_ratio, burn_bw, b_col, color_on)} {st.burn_elapsed:4.1f}/{st.burn_sec}s It={st.burn_iters:<3d} Pk={st.burn_max_g:.0f}/{st.burn_max_m:.0f}C {st.burn_max_p:.0f}W E={st.burn_err}"
    else:
        b_hdr = f"Burn: {badge(st.burn_gate[0], color_on)} {st.burn_gate[1]}"
    r4_rows = [b_hdr]
    tail_ev = st.events[-10:]
    while len(tail_ev) < 10:
        tail_ev.insert(0, colorize(color_on, GRY, "-"))
    r4_rows.extend(tail_ev)
    box_r4 = make_box("TIMED STABILITY BURN & LIVE EVENT LOG", r4_rows, right_w, color_on, CYN, BWHT)
    right_lines = box_r1 + box_r2 + box_r3 + box_r4

    # Equalize heights just in case
    while len(left_lines) < len(right_lines):
        left_lines.append(" " * left_w)
    while len(right_lines) < len(left_lines):
        right_lines.append(" " * right_w)

    if dual:
        body = [f"{l}  {r}" for l, r in zip(left_lines, right_lines)]
    else:
        body = left_lines + right_lines

    # ---------------- BOTTOM VERDICT FOOTER (4 rows) ----------------
    nvl_tag = "ENABLED" if "ENABLED" in st.bar0.get("nvlink_text", "") else ("ACTIVE" if "Active" in st.nvlink.get("driver_summary", "") else st.bar0.get("nvlink_text", "N/A"))
    bf16_r = st.gemm["BF16"]["rate"]
    fp64_r = st.gemm["FP64"]["rate"]
    summary_line = (
        f"{top_pill}  SN={sn_short} | SM={sm} | VRAM={vram_s} | NVLink={nvl_tag} | "
        f"MIG={st.mig_str.split(' ')[0]} | ECC={ecc_mode} | BF16={bf16_r:.1f}TF | FP64={fp64_r:.1f}TF | "
        f"HBM={st.hbm_avg_bw:.0f}GB/s(B={st.hbm_bad_total}) | {st.xid_str}"
    )
    rep_line = f"Report: {st.report_path}" if st.report_path else colorize(color_on, GRY, f"Report: will archive on completion -> {st.report_dir}")
    footer = make_banner([summary_line, rep_line], total_w, color_on, border_code=top_border)

    return banner + body + footer


class DashboardRenderer:
    def __init__(self, stdout_is_tty: bool, tty_dev: str, color_on: bool, plain: bool, width_override: int = 0):
        self.plain = plain
        self.color_on = color_on
        self.stdout_is_tty = stdout_is_tty
        self.tty_fh = None
        self.tty_is_same_as_stdout = False
        self.last_lines = []
        self.initialized_live = False

        if tty_dev:
            try:
                if stdout_is_tty and os.path.exists(tty_dev):
                    try:
                        if os.path.samefile(os.ttyname(sys.stdout.fileno()), tty_dev):
                            self.tty_is_same_as_stdout = True
                    except Exception:
                        pass
                if not self.tty_is_same_as_stdout:
                    self.tty_fh = open(tty_dev, "w", encoding="utf-8", errors="replace")
            except OSError as e:
                print(f"WARN: cannot mirror output to {tty_dev}: {e}", flush=True)

        self.live_stdout = (not plain) and stdout_is_tty
        self.live_tty = (not plain) and (self.tty_fh is not None)
        self.width_override = width_override

    def _compute_width(self) -> int:
        if self.width_override >= 80:
            return self.width_override
        cols_list = []
        if self.live_stdout:
            sz = get_fd_winsize(sys.stdout.fileno())
            if sz:
                cols_list.append(sz[0])
        if self.live_tty and self.tty_fh is not None:
            sz = get_fd_winsize(self.tty_fh.fileno())
            if sz:
                cols_list.append(sz[0])
        if not cols_list:
            cols_list.append(shutil.get_terminal_size((160, 48)).columns)
        cols = min(cols_list)
        if cols >= 118:
            return max(118, min(cols - 2, 184))
        return max(80, cols - 2)

    def _write_frame(self, fh, lines: list, first_draw: bool) -> None:
        buf = []
        if first_draw:
            buf.append("\x1b[2J\x1b[H\x1b[?25l")
        else:
            buf.append("\x1b[H")
        for line in lines:
            buf.append(line + "\x1b[K\n")
        buf.append("\x1b[J")
        fh.write("".join(buf))
        fh.flush()

    def render(self, st: DashboardState, force: bool = False) -> None:
        w = self._compute_width()
        lines = render_dashboard(st, w, self.color_on)
        self.last_lines = [strip_ansi(x) for x in lines]

        if self.live_stdout:
            self._write_frame(sys.stdout, lines, not self.initialized_live)
        if self.live_tty and self.tty_fh is not None:
            try:
                self._write_frame(self.tty_fh, lines, not self.initialized_live)
            except OSError:
                self.tty_fh = None
                self.live_tty = False
        if self.live_stdout or self.live_tty:
            self.initialized_live = True
        elif force and not self.plain:
            # Non-TTY stdout without --tty: print final frame cleanly once
            sys.stdout.write("\n".join(self.last_lines) + "\n")
            sys.stdout.flush()

    def close(self) -> None:
        if self.initialized_live:
            if self.live_stdout:
                try:
                    sys.stdout.write("\x1b[?25h")
                    sys.stdout.flush()
                except Exception:
                    pass
            if self.tty_fh is not None:
                try:
                    self.tty_fh.write("\x1b[?25h")
                    self.tty_fh.flush()
                except Exception:
                    pass
        if self.tty_fh is not None:
            try:
                self.tty_fh.close()
            except Exception:
                pass
            self.tty_fh = None


class CUVIDDECODECAPS(ctypes.Structure):
    _fields_ = [
        ("eCodecType", ctypes.c_int),
        ("eChromaFormat", ctypes.c_int),
        ("nBitDepthMinus8", ctypes.c_uint),
        ("reserved1", ctypes.c_uint * 3),
        ("bIsSupported", ctypes.c_ubyte),
        ("nNumNVDECs", ctypes.c_ubyte),
        ("nOutputFormatMask", ctypes.c_ushort),
        ("nMaxWidth", ctypes.c_uint),
        ("nMaxHeight", ctypes.c_uint),
        ("nMaxMBCount", ctypes.c_uint),
        ("nMinWidth", ctypes.c_ushort),
        ("nMinHeight", ctypes.c_ushort),
        ("bIsHistogramSupported", ctypes.c_ubyte),
        ("nCounterBitDepth", ctypes.c_ubyte),
        ("nMaxHistogramBins", ctypes.c_ushort),
        ("reserved3", ctypes.c_uint * 10),
    ]


def sh(cmd: str, timeout: int = 30):
    p = subprocess.run(cmd, shell=True, text=True, capture_output=True, timeout=timeout)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def load_cuda_driver():
    lib = ctypes.CDLL("libcuda.so.1")
    lib.cuInit.argtypes = [ctypes.c_uint]
    lib.cuInit.restype = ctypes.c_int
    lib.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
    lib.cuDeviceGet.restype = ctypes.c_int
    lib.cuDeviceGetName.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
    lib.cuDeviceGetName.restype = ctypes.c_int
    lib.cuDeviceTotalMem_v2.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.c_int]
    lib.cuDeviceTotalMem_v2.restype = ctypes.c_int
    lib.cuDeviceGetAttribute.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_int]
    lib.cuDeviceGetAttribute.restype = ctypes.c_int
    lib.cuCtxCreate_v2.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint, ctypes.c_int]
    lib.cuCtxCreate_v2.restype = ctypes.c_int
    lib.cuCtxDestroy_v2.argtypes = [ctypes.c_void_p]
    lib.cuCtxDestroy_v2.restype = ctypes.c_int
    lib.cuMemGetInfo_v2.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
    lib.cuMemGetInfo_v2.restype = ctypes.c_int
    lib.cuMemAlloc_v2.argtypes = [ctypes.POINTER(ctypes.c_uint64), ctypes.c_size_t]
    lib.cuMemAlloc_v2.restype = ctypes.c_int
    lib.cuMemsetD32_v2.argtypes = [ctypes.c_uint64, ctypes.c_uint, ctypes.c_size_t]
    lib.cuMemsetD32_v2.restype = ctypes.c_int
    lib.cuMemHostAlloc.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t, ctypes.c_uint]
    lib.cuMemHostAlloc.restype = ctypes.c_int
    lib.cuMemcpyDtoH_v2.argtypes = [ctypes.c_void_p, ctypes.c_uint64, ctypes.c_size_t]
    lib.cuMemcpyDtoH_v2.restype = ctypes.c_int
    lib.cuCtxSynchronize.argtypes = []
    lib.cuCtxSynchronize.restype = ctypes.c_int
    lib.cuMemFree_v2.argtypes = [ctypes.c_uint64]
    lib.cuMemFree_v2.restype = ctypes.c_int
    lib.cuMemFreeHost.argtypes = [ctypes.c_void_p]
    lib.cuMemFreeHost.restype = ctypes.c_int
    return lib


def must_cu(rc: int, step: str) -> None:
    if rc != 0:
        raise RuntimeError(f"{step} failed with CUDA driver rc={rc}")


def parse_nvidia_smi_csv(gpu_idx: int) -> dict:
    fields = [
        "index",
        "name",
        "serial",
        "uuid",
        "pci.bus_id",
        "vbios_version",
        "driver_version",
        "memory.total",
        "power.limit",
        "power.max_limit",
        "pcie.link.gen.current",
        "pcie.link.gen.max",
        "pcie.link.width.current",
        "pcie.link.width.max",
        "clocks.current.sm",
        "clocks.max.sm",
        "clocks.current.memory",
        "clocks.max.memory",
        "pstate",
        "clocks_event_reasons.active",
        "temperature.gpu",
        "temperature.memory",
        "power.draw",
        "ecc.mode.current",
        "ecc.errors.uncorrected.volatile.total",
        "ecc.errors.uncorrected.aggregate.total",
        "ecc.errors.corrected.aggregate.total",
    ]
    cmd = f"nvidia-smi -i {gpu_idx} --query-gpu={','.join(fields)} --format=csv,noheader"
    rc, out, err = sh(cmd)
    if rc != 0 or not out:
        raise RuntimeError(f"nvidia-smi failed (rc={rc}): {err or out}")
    parts = [x.strip() for x in out.splitlines()[0].split(",")]
    return dict(zip(fields, parts))


def poll_live_telemetry(gpu_idx: int, st: DashboardState) -> str:
    fields = [
        "temperature.gpu",
        "temperature.memory",
        "power.draw",
        "clocks.current.sm",
        "clocks.current.memory",
        "pstate",
        "clocks_event_reasons.active",
        "ecc.errors.uncorrected.volatile.total",
    ]
    rc, out, _ = sh(f"nvidia-smi -i {gpu_idx} --query-gpu={','.join(fields)} --format=csv,noheader,nounits")
    if rc != 0 or not out:
        return st.burn_ecc_u
    vals = [x.strip() for x in out.splitlines()[0].split(",")]
    if len(vals) == len(fields):
        st.live_gpu_temp = parse_float(vals[0], st.live_gpu_temp)
        st.live_mem_temp = parse_float(vals[1], st.live_mem_temp)
        st.live_pwr = parse_float(vals[2], st.live_pwr)
        st.live_sm_clk = parse_float(vals[3], st.live_sm_clk)
        st.live_mem_clk = parse_float(vals[4], st.live_mem_clk)
        st.live_pstate = vals[5]
        st.live_throttle = decode_throttle(vals[6])
        return vals[7]
    return st.burn_ecc_u


def _first_non_na(text: str, key: str) -> str:
    for m in re.finditer(rf"^\s*{re.escape(key)}\s*:\s*(.+)$", text, re.MULTILINE):
        val = m.group(1).strip()
        if val and val.upper() not in ("N/A", "[N/A]"):
            return val
    return "N/A"


def parse_extended_smi_q(gpu_idx: int) -> dict:
    info = {"inforom": {}, "remapper": {"Uncorrectable Error": "N/A", "Correctable Error": "N/A", "Pending": "N/A", "Failure": "N/A", "Max": "N/A"}}
    rc, out, _ = sh(f"nvidia-smi -i {gpu_idx} -q")
    if rc == 0 and out:
        for k in (
            "Product Architecture",
            "Board Part Number",
            "GPU Part Number",
            "KMD Version",
            "Driver Version",
            "CUDA UMD Version",
            "CUDA Version",
            "GSP Firmware Version",
            "Persistence Mode",
            "Compute Mode",
            "Display Active",
            "Replays Since Reset",
            "Replay Number Rollovers",
            "Tx Throughput",
            "Rx Throughput",
            "GPU Slowdown Temp",
            "GPU Shutdown Temp",
            "Default Power Limit",
            "Min Power Limit",
            "Max Power Limit",
        ):
            val = _first_non_na(out, k)
            if k in ("KMD Version", "Driver Version", "CUDA UMD Version", "CUDA Version") and "[" in val:
                val = val.split("[", 1)[0].strip()
            info[k] = val
        for k in ("Image Version", "OEM Object", "ECC Object", "Power Management Object"):
            v = _first_non_na(out, k)
            if v != "N/A":
                info["inforom"][k] = v

    rc_rr, out_rr, _ = sh(f"nvidia-smi -i {gpu_idx} -q -d ROW_REMAPPER")
    if rc_rr == 0 and out_rr:
        for k, pat in {
            "Correctable Error": r"Correctable Error\s*:\s*(.+)",
            "Uncorrectable Error": r"Uncorrectable Error\s*:\s*(.+)",
            "Pending": r"Pending\s*:\s*(.+)",
            "Failure": r"Remapping Failure Occurred\s*:\s*(.+)",
            "Max": r"Max\s*:\s*(.+)",
        }.items():
            m = re.search(pat, out_rr)
            if m:
                info["remapper"][k] = m.group(1).strip()
    return info


def probe_system_and_driver_stack() -> dict:
    os_pretty = "Linux"
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    os_pretty = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    kernel = os.uname().release

    rc_lic, lic_out, _ = sh("modinfo -F license nvidia 2>/dev/null || true")
    mod_license = lic_out.splitlines()[0].strip() if (rc_lic == 0 and lic_out.strip()) else "N/A"
    if "MIT" in mod_license or "GPL" in mod_license:
        mod_kind = "Open"
    elif mod_license != "N/A":
        mod_kind = "Proprietary"
    else:
        mod_kind = ""

    torch_ver = "N/A"
    cudnn_ver = "N/A"
    try:
        import torch

        torch_ver = str(torch.__version__)
        cv = torch.backends.cudnn.version()
        if isinstance(cv, int) and cv > 0:
            maj = cv // 10000 if cv >= 10000 else cv // 1000
            if cv >= 10000:
                minor = (cv % 10000) // 100
                patch = cv % 100
            else:
                minor = (cv % 1000) // 100
                patch = cv % 100
            cudnn_ver = f"{maj}.{minor}.{patch}"
    except Exception:
        pass

    return {
        "os_pretty": os_pretty,
        "kernel": kernel,
        "mod_license": mod_license,
        "mod_kind": mod_kind,
        "torch_ver": torch_ver,
        "cudnn_ver": cudnn_ver,
    }


def normalize_bdf(bus_id: str) -> str:
    parts = bus_id.strip().lower().split(":")
    if len(parts) == 3 and len(parts[0]) >= 4:
        return f"{parts[0][-4:]}:{parts[1]}:{parts[2]}"
    return bus_id.strip().lower()


def probe_lspci_bar1(bdf: str):
    rc, out, _ = sh(f"lspci -vv -s {bdf}")
    if rc != 0:
        return "N/A", "N/A"
    subsys, bar1 = "N/A", "N/A"
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("Subsystem:"):
            subsys = s.split(":", 1)[1].strip()
        elif "Region 1:" in s or "BAR 1:" in s:
            m = re.search(r"\[size=([^\]]+)\]", s)
            if m:
                bar1 = m.group(1)
            elif "current size:" in s:
                m2 = re.search(r"current size:\s*([^,]+)", s)
                if m2:
                    bar1 = m2.group(1).strip()
    return subsys, bar1


def probe_nvlink(gpu_idx: int) -> dict:
    rc_l, out_l, _ = sh("nvidia-smi -L")
    gpu_cnt = len([ln for ln in out_l.splitlines() if ln.strip().startswith("GPU ")]) if rc_l == 0 else 1

    rc_s, out_s, err_s = sh(f"nvidia-smi nvlink -s -i {gpu_idx}")
    blob = (out_s + "\n" + err_s).strip()
    links = re.findall(r"Link\s+\d+:\s*([^\n]+)", out_s)
    active_links = [lk for lk in links if "GB/s" in lk or "active" in lk.lower() and "inactive" not in lk.lower()]

    topo_nv = []
    if gpu_cnt >= 2:
        rc_t, out_t, _ = sh("nvidia-smi topo -m")
        if rc_t == 0 and out_t:
            topo_nv = sorted(set(re.findall(r"\bNV\d+\b", out_t)))

    if active_links:
        spd = re.search(r"([\d.]+\s*GB/s)", active_links[0])
        spd_s = spd.group(1) if spd else "OK"
        topo_s = f" | Topo:{','.join(topo_nv)}" if topo_nv else ""
        summary = f"Active {len(active_links)} links @ {spd_s}{topo_s}"
    else:
        if gpu_cnt >= 2:
            summary = f"Inactive ({gpu_cnt} GPUs / No Bridge)"
        else:
            summary = "Inactive (1 GPU / No Bridge)"
    return {"gpu_count": gpu_cnt, "active_links": len(active_links), "topo_nv": topo_nv, "driver_summary": summary}


def probe_bar0_registers(bdf: str) -> dict:
    if os.geteuid() != 0:
        return {"error": "Need sudo for BAR0 /dev/mem"}
    try:
        with open(f"/sys/bus/pci/devices/{bdf}/resource", "r", encoding="utf-8") as f:
            bar0_phys = int(f.readline().strip().split()[0], 16)
        fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)
        try:
            pg = mmap.PAGESIZE

            def rd_phys(off: int) -> int:
                addr = bar0_phys + off
                base = addr & ~(pg - 1)
                delta = addr - base
                mm = mmap.mmap(fd, pg, mmap.MAP_SHARED, mmap.PROT_READ, offset=base)
                try:
                    return struct.unpack("<I", mm[delta:delta + 4])[0]
                finally:
                    mm.close()

            devida = rd_phys(0x8204D8)
            devidb = rd_phys(0x82056C)
            nvlink_st = rd_phys(0x820DB8)
            nvdec_st = rd_phys(0x820C24)
            nvjpg_st = rd_phys(0x820C0C)
            ofa_st = rd_phys(0x820E34)
            opt_ecc = rd_phys(0x820228)
            ss_dp = rd_phys(0x820224)
            fbp_st = rd_phys(0x820D38)
            fbpa_st = rd_phys(0x820C18)
            gpc_st = rd_phys(0x820C1C)
            sys_pipe_st = rd_phys(0x820E30)

            disabled_fbpa = {i for i in range(24) if (fbpa_st >> i) & 1}
            active_total = 24 - len(disabled_fbpa)
            active_41 = 0
            bad_fbpa = []
            for i in range(24):
                if i in disabled_fbpa:
                    continue
                v = rd_phys(0x900470 + i * 0x4000)
                if v == 0x41:
                    active_41 += 1
                else:
                    bad_fbpa.append((i, hex(v)))

            r_823814 = rd_phys(0x823814)
            l2_b15 = (r_823814 >> 15) & 1
            dram_b16 = (r_823814 >> 16) & 1
            r_9a0084 = rd_phys(0x9A0084) & 1
            r_17e318 = rd_phys(0x17E318) & 1
            r_17e21c = rd_phys(0x17E21C) & 1

            gpc_active = 8 - popcount(gpc_st & 0xFF)
            fbp_active = 12 - popcount(fbp_st & 0xFFF)
            sysp_active = 8 - popcount(sys_pipe_st & 0xFF)

            nvlink_text = f"0x{nvlink_st:08x} [ENABLED]" if nvlink_st == 0 else f"MASK=0x{nvlink_st:08x}"
            ids_text = f"DEVIDA=0x{devida:04X} | DEVIDB=0x{devidb:04X}"
            if devidb == 0x20F5:
                ids_text += " (VF OK)"
            media_fuse = f"NVJPG={'OK' if nvjpg_st == 0 else hex(nvjpg_st)} OFA={'OK' if ofa_st == 0 else hex(ofa_st)}"
            ecc_text = f"FBPA {active_41}/{active_total}(0x41) | L2={l2_b15} DRAM={dram_b16} OPT={opt_ecc & 1}"
            silicon_text = f"SS_DP={ss_dp} | SysPipe={sysp_active}/8 | Aux={r_9a0084}/{r_17e318}/{r_17e21c}"

            return {
                "devida": devida,
                "devidb": devidb,
                "nvlink_st": nvlink_st,
                "nvlink_text": nvlink_text,
                "nvdec_st": nvdec_st,
                "nvjpg_st": nvjpg_st,
                "ofa_st": ofa_st,
                "opt_ecc": opt_ecc,
                "ss_dp": ss_dp,
                "fbp_active": fbp_active,
                "gpc_active": gpc_active,
                "sysp_active": sysp_active,
                "fbpa_41": active_41,
                "fbpa_total": active_total,
                "bad_fbpa": bad_fbpa,
                "l2_b15": l2_b15,
                "dram_b16": dram_b16,
                "ids_text": ids_text,
                "media_fuse": media_fuse,
                "ecc_text": ecc_text,
                "silicon_text": silicon_text,
            }
        finally:
            os.close(fd)
    except Exception as e:
        return {"error": f"BAR0 skip: {e}"}


def probe_cuda_and_nvdec(gpu_idx: int) -> dict:
    lib = load_cuda_driver()
    must_cu(lib.cuInit(0), "cuInit")
    dev = ctypes.c_int()
    must_cu(lib.cuDeviceGet(ctypes.byref(dev), gpu_idx), "cuDeviceGet")
    name_buf = ctypes.create_string_buffer(256)
    must_cu(lib.cuDeviceGetName(name_buf, 256, dev.value), "cuDeviceGetName")
    total_mem = ctypes.c_size_t()
    must_cu(lib.cuDeviceTotalMem_v2(ctypes.byref(total_mem), dev.value), "cuDeviceTotalMem_v2")

    def attr(aid: int) -> int:
        v = ctypes.c_int()
        must_cu(lib.cuDeviceGetAttribute(ctypes.byref(v), aid, dev.value), f"cuDeviceGetAttribute({aid})")
        return v.value

    sm = attr(CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT)
    ecc = attr(CU_DEVICE_ATTRIBUTE_ECC_ENABLED)
    cc_maj = attr(CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR)
    cc_min = attr(CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR)

    nvdec_count = None
    codecs_ok = []
    ctx = ctypes.c_void_p()
    must_cu(lib.cuCtxCreate_v2(ctypes.byref(ctx), 0, dev.value), "cuCtxCreate_v2")
    try:
        try:
            libcuvid = ctypes.CDLL("libnvcuvid.so.1")
            libcuvid.cuvidGetDecoderCaps.argtypes = [ctypes.POINTER(CUVIDDECODECAPS)]
            libcuvid.cuvidGetDecoderCaps.restype = ctypes.c_int
            for cname, cid in CODEC_PROBES:
                caps = CUVIDDECODECAPS()
                caps.eCodecType = cid
                caps.eChromaFormat = 1
                caps.nBitDepthMinus8 = 0
                if libcuvid.cuvidGetDecoderCaps(ctypes.byref(caps)) == 0 and caps.bIsSupported:
                    codecs_ok.append(cname)
                    if cname == "H264":
                        nvdec_count = int(caps.nNumNVDECs)
        except OSError:
            nvdec_count = None
    finally:
        lib.cuCtxDestroy_v2(ctx)

    nvdec_str = f"{nvdec_count}x NVDEC" if nvdec_count is not None else "N/A"
    c_list = "/".join([c for c in codecs_ok if c != "NVJPG"]) if codecs_ok else "no-cuvid"
    media_summary = f"{nvdec_str} ({c_list})"
    return {
        "cuda_name": name_buf.value.decode("utf-8", "replace"),
        "cuda_vram_mib": total_mem.value / (1024 ** 2),
        "sm": sm,
        "ecc_enabled": ecc,
        "cc": f"{cc_maj}.{cc_min}",
        "nvdec": nvdec_count,
        "codecs": codecs_ok,
        "media_summary": media_summary,
    }


def probe_mig(gpu_idx: int, skip_mig: bool):
    if skip_mig:
        return "SKIPPED", True
    if os.geteuid() != 0:
        return "SKIPPED (sudo)", True
    sh(f"nvidia-smi -i {gpu_idx} -pm 1")
    rc_on, out_on, err_on = sh(f"nvidia-smi -i {gpu_idx} -mig 1")
    if rc_on != 0:
        return f"FAIL ({err_on or out_on})", False
    rc_list, out_list, _ = sh(f"nvidia-smi mig -i {gpu_idx} -lgip")
    sh(f"nvidia-smi -i {gpu_idx} -mig 0")
    if rc_list != 0:
        return "FAIL (mig -lgip)", False
    m = re.search(r"MIG\s+1g\.\d+gb\s+\d+\s+(\d+/\d+)", out_list)
    inst = m.group(1) if m else "OK"
    ok = inst in ("8/8", "7/7", "OK")
    return f"{inst} (toggle clean)", ok


def check_dmesg_xid_aer():
    rc, out, _ = sh("dmesg | grep -iE 'Xid|AER:' | grep -v 'ACPI.*AER' || true")
    if rc != 0:
        return "SKIPPED (sudo)", True
    lines = [ln for ln in out.splitlines() if ln.strip()]
    return f"{len(lines)} lines" if lines else "0 Xid / 0 AER", len(lines) == 0


def run_gemm_suite(st: DashboardState, ui: DashboardRenderer, gpu_idx: int, sm_count: int):
    import torch

    torch.cuda.set_device(gpu_idx)
    t_stage = time.monotonic()
    st.stages["2"][0] = "RUN"
    st.add_event("Stage 2: starting N=8192 GEMM suite")
    ui.render(st)

    specs = [
        ("FP64", torch.float64, False, False),
        ("FP32", torch.float32, False, False),
        ("TF32", torch.float32, True, False),
        ("BF16", torch.bfloat16, False, False),
        ("FP16", torch.float16, False, False),
        ("INT8", torch.int8, False, True),
    ]
    rates = {}
    try:
        for idx, (label, dtype, allow_tf32, is_int8) in enumerate(specs):
            st.active_task = f"GEMM {label} (N=8192)..."
            st.gemm[label]["state"] = "RUN"
            st.overall_pct = 20.0 + (idx / len(specs)) * 25.0
            ui.render(st)

            n, warmup, iters = 8192, 3, 10
            torch.backends.cuda.matmul.allow_tf32 = allow_tf32
            if is_int8:
                a = torch.randint(-127, 127, (n, n), device="cuda", dtype=torch.int8)
                b = torch.randint(-127, 127, (n, n), device="cuda", dtype=torch.int8).t()
                fn = lambda: torch._int_mm(a, b)
            else:
                a = torch.randn((n, n), device="cuda", dtype=dtype)
                b = torch.randn((n, n), device="cuda", dtype=dtype)
                fn = lambda: torch.matmul(a, b)
            for _ in range(warmup):
                c = fn()
            torch.cuda.synchronize()
            s = torch.cuda.Event(enable_timing=True)
            e = torch.cuda.Event(enable_timing=True)
            s.record()
            for _ in range(iters):
                c = fn()
            e.record()
            torch.cuda.synchronize()
            avg_ms = s.elapsed_time(e) / iters
            rate = (2.0 * (n ** 3)) / (avg_ms * 1e-3) / 1e12
            finite_ok = True if is_int8 else bool(torch.isfinite(c[:16, :16]).all().item())
            del a, b, c
            torch.cuda.empty_cache()

            rates[label] = rate
            st.gemm[label]["rate"] = rate
            st.gemm[label]["ms"] = avg_ms
            st.gemm[label]["state"] = "PASS" if finite_ok else "FAIL"
            poll_live_telemetry(gpu_idx, st)
            st.add_event(f"GEMM {label}: {rate:.2f} {st.gemm[label]['unit']} ({avg_ms:.2f}ms)")
            ui.render(st)
            if not finite_ok:
                raise RuntimeError(f"{label} produced non-finite values")

        fp64_min = 12.0 * (sm_count / 108.0)
        ok = (rates["FP64"] >= fp64_min * 0.95) and (rates["FP32"] >= 14.0) and (rates["BF16"] >= 150.0)
        st.gemm_gate = ("PASS" if ok else "FAIL", f"FP64={rates['FP64']:.2f}TF BF16={rates['BF16']:.2f}TF")
        st.stages["2"] = ["PASS" if ok else "FAIL", time.monotonic() - t_stage]
        st.overall_pct = 45.0
        ui.render(st)
        return rates, ok
    except Exception as e:
        st.gemm_gate = ("FAIL", str(e)[:40])
        st.stages["2"] = ["FAIL", time.monotonic() - t_stage]
        st.add_event(f"GEMM FAIL: {e}")
        ui.render(st)
        raise


def run_hbm_full_verify(st: DashboardState, ui: DashboardRenderer, gpu_idx: int):
    import numpy as np

    t_stage = time.monotonic()
    st.stages["3"][0] = "RUN"
    st.active_task = "Allocating full HBM2e buffer..."
    st.add_event("Stage 3: starting 6-pattern HBM2e verify")
    ui.render(st)

    lib = load_cuda_driver()
    must_cu(lib.cuInit(0), "cuInit")
    dev = ctypes.c_int()
    must_cu(lib.cuDeviceGet(ctypes.byref(dev), gpu_idx), "cuDeviceGet")
    ctx = ctypes.c_void_p()
    must_cu(lib.cuCtxCreate_v2(ctypes.byref(ctx), 0, dev.value), "cuCtxCreate_v2")

    free_b, total_b = ctypes.c_size_t(), ctypes.c_size_t()
    must_cu(lib.cuMemGetInfo_v2(ctypes.byref(free_b), ctypes.byref(total_b)), "cuMemGetInfo_v2")
    target_chunks = min(304, max(16, (free_b.value - 3 * 1024 ** 3) // CHUNK_BYTES))
    total_bytes = target_chunks * CHUNK_BYTES
    st.hbm_alloc = f"{target_chunks * CHUNK_MB / 1024:.1f} GiB ({target_chunks}x{CHUNK_MB}M)"
    ui.render(st)

    d_ptr = ctypes.c_uint64(0)
    h_ptr = ctypes.c_void_p(0)
    try:
        must_cu(lib.cuMemAlloc_v2(ctypes.byref(d_ptr), total_bytes), f"cuMemAlloc_v2({target_chunks*CHUNK_MB} MiB)")
        must_cu(lib.cuMemHostAlloc(ctypes.byref(h_ptr), CHUNK_BYTES, 0), "cuMemHostAlloc")
        host_arr = np.ctypeslib.as_array((ctypes.c_uint32 * CHUNK_WORDS).from_address(h_ptr.value))

        for i in range(target_chunks):
            must_cu(lib.cuMemsetD32_v2(d_ptr.value + i * CHUNK_BYTES, 0x00000000, CHUNK_WORDS), "cuMemsetD32_v2 warmup")
        must_cu(lib.cuCtxSynchronize(), "cuCtxSynchronize warmup")

        patterns = [
            ("all_ones_0xFFFFFFFF", lambda i: 0xFFFFFFFF),
            ("all_zero_0x00000000", lambda i: 0x00000000),
            ("alt_0xAAAAAAAA", lambda i: 0xAAAAAAAA),
            ("alt_0x55555555", lambda i: 0x55555555),
            ("addr_unique", lambda i: (0xA5000000 | i) & 0xFFFFFFFF),
            ("addr_unique_inv", lambda i: (~(0xA5000000 | i)) & 0xFFFFFFFF),
        ]

        total_bad = 0
        write_bws = []
        for idx, (pname, pat_fn) in enumerate(patterns):
            st.hbm[pname]["state"] = "RUN"
            st.active_task = f"HBM2e pattern {idx + 1}/6: {pname}"
            st.overall_pct = 45.0 + (idx / len(patterns)) * 30.0
            ui.render(st)

            t0 = time.perf_counter()
            for i in range(target_chunks):
                must_cu(lib.cuMemsetD32_v2(d_ptr.value + i * CHUNK_BYTES, pat_fn(i), CHUNK_WORDS), f"memset {pname}")
            must_cu(lib.cuCtxSynchronize(), f"sync {pname}")
            bw_w = total_bytes / (time.perf_counter() - t0) / 1e9
            write_bws.append(bw_w)

            bad_chunks = 0
            dtoh_dt = 0.0
            for i in range(target_chunks):
                tc0 = time.perf_counter()
                must_cu(lib.cuMemcpyDtoH_v2(h_ptr, d_ptr.value + i * CHUNK_BYTES, CHUNK_BYTES), f"dtoh {pname}")
                dtoh_dt += time.perf_counter() - tc0
                want = np.uint32(pat_fn(i))
                if not np.all(host_arr == want):
                    bad_chunks += 1
            bw_r = total_bytes / dtoh_dt / 1e9
            total_bad += bad_chunks
            st.hbm[pname] = {"state": "PASS" if bad_chunks == 0 else "FAIL", "write_bw": bw_w, "dtoh_bw": bw_r, "bad": bad_chunks}
            st.hbm_avg_bw = sum(write_bws) / len(write_bws)
            st.hbm_bad_total = total_bad
            poll_live_telemetry(gpu_idx, st)
            st.add_event(f"HBM {pname}: W={bw_w:.0f}GB/s bad={bad_chunks}")
            ui.render(st)

        ok = total_bad == 0
        st.hbm_gate = ("PASS" if ok else "FAIL", f"AvgW={st.hbm_avg_bw:.2f}GB/s | total_bad={total_bad}")
        st.stages["3"] = ["PASS" if ok else "FAIL", time.monotonic() - t_stage]
        st.overall_pct = 75.0
        ui.render(st)
        return {"hbm_gib": target_chunks * CHUNK_MB / 1024, "avg_bw": st.hbm_avg_bw, "bad_blocks": total_bad}, ok
    finally:
        if h_ptr.value:
            lib.cuMemFreeHost(h_ptr)
        if d_ptr.value:
            lib.cuMemFree_v2(d_ptr)
        lib.cuCtxDestroy_v2(ctx)


def run_timed_burn(st: DashboardState, ui: DashboardRenderer, gpu_idx: int, burn_sec: int, total_vram_mib: float):
    import torch

    if burn_sec <= 0:
        st.burn_gate = ("SKIP", "Disabled (--burn 0)")
        st.stages["4"] = ["SKIP", 0.0]
        st.overall_pct = 96.0
        ui.render(st)
        return {"max_temp": "N/A", "max_mem_temp": "N/A", "max_power": "N/A", "burn_err": 0}, True

    t_stage = time.monotonic()
    st.stages["4"][0] = "RUN"
    st.active_task = f"Timed BF16+FP64 burn ({burn_sec}s)..."
    st.add_event(f"Stage 4: starting {burn_sec}s BF16+FP64 burn")
    ui.render(st)

    torch.cuda.set_device(gpu_idx)
    n_bf16 = 12288 if total_vram_mib > 50000 else 8192
    n_fp64 = 8192

    a16 = torch.randn((n_bf16, n_bf16), device="cuda", dtype=torch.bfloat16)
    b16 = torch.randn((n_bf16, n_bf16), device="cuda", dtype=torch.bfloat16)
    a64 = torch.randn((n_fp64, n_fp64), device="cuda", dtype=torch.float64)
    b64 = torch.randn((n_fp64, n_fp64), device="cuda", dtype=torch.float64)

    chk_a = torch.randn((1024, 1024), device="cuda", dtype=torch.float32)
    chk_b = torch.randn((1024, 1024), device="cuda", dtype=torch.float32)
    torch.backends.cuda.matmul.allow_tf32 = False
    golden = torch.matmul(chk_a, chk_b).cpu()

    t_start = time.monotonic()
    t_last_ui = t_start - 1.5
    t_last_ev = t_start - 5.0
    iters = 0
    err_cnt = 0

    try:
        while time.monotonic() - t_start < burn_sec:
            t0 = time.perf_counter()
            c16 = torch.matmul(a16, b16)
            torch.cuda.synchronize()
            t1 = time.perf_counter()
            c64 = torch.matmul(a64, b64)
            torch.cuda.synchronize()
            t2 = time.perf_counter()

            chk = torch.matmul(chk_a, chk_b)
            if not torch.isfinite(c16[:8, :8]).all().item() or not torch.isfinite(c64[:8, :8]).all().item():
                err_cnt += 1
            if not torch.allclose(chk.cpu(), golden, rtol=1e-4, atol=1e-4):
                err_cnt += 1

            iters += 1
            now = time.monotonic()
            elapsed = min(float(burn_sec), now - t_start)
            st.burn_elapsed = elapsed
            st.burn_iters = iters
            st.burn_err = err_cnt
            st.burn_bf16 = (2.0 * (n_bf16 ** 3)) / max(1e-6, (t1 - t0)) / 1e12
            st.burn_fp64 = (2.0 * (n_fp64 ** 3)) / max(1e-6, (t2 - t1)) / 1e12

            if (now - t_last_ui >= 1.0) or (now - t_start >= burn_sec):
                t_last_ui = now
                st.burn_ecc_u = poll_live_telemetry(gpu_idx, st)
                st.burn_max_g = max(st.burn_max_g, st.live_gpu_temp)
                st.burn_max_m = max(st.burn_max_m, st.live_mem_temp)
                st.burn_max_p = max(st.burn_max_p, st.live_pwr)
                st.overall_pct = 75.0 + (elapsed / max(1.0, burn_sec)) * 21.0
                if (now - t_last_ev >= 5.0) or (now - t_start >= burn_sec):
                    t_last_ev = now
                    st.add_event(
                        f"t={elapsed:4.1f}s {st.live_gpu_temp:.0f}/{st.live_mem_temp:.0f}C {st.live_pwr:.0f}W BF16={st.burn_bf16:.0f}TF FP64={st.burn_fp64:.1f}TF E={err_cnt}"
                    )
                ui.render(st)
    finally:
        del a16, b16, a64, b64, chk_a, chk_b, golden
        torch.cuda.empty_cache()

    ok = err_cnt == 0
    st.burn_gate = ("PASS" if ok else "FAIL", f"it={iters} pk={st.burn_max_g:.0f}/{st.burn_max_m:.0f}C {st.burn_max_p:.0f}W E={err_cnt}")
    st.stages["4"] = ["PASS" if ok else "FAIL", time.monotonic() - t_stage]
    st.overall_pct = 96.0
    ui.render(st)
    return {
        "max_temp": f"{st.burn_max_g:.1f}",
        "max_mem_temp": f"{st.burn_max_m:.1f}",
        "max_power": f"{st.burn_max_p:.1f}",
        "burn_err": err_cnt,
    }, ok


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify & burn-in an NVIDIA A100 80GB/40GB GPU.")
    ap.add_argument("--gpu", type=int, default=0, help="GPU index (default: 0)")
    ap.add_argument("--burn", type=int, default=30, help="Timed BF16+FP64 burn duration in seconds (default: 30)")
    ap.add_argument("--info", action="store_true", help="Identity check only (~3s; skip GEMM/HBM/burn)")
    ap.add_argument("--no-hbm", action="store_true", help="Skip 6-pattern full HBM check")
    ap.add_argument("--no-mig", action="store_true", help="Skip MIG toggle test")
    ap.add_argument("--no-color", action="store_true", help="Disable ANSI color")
    ap.add_argument("--plain", action="store_true", help="Disable live dual-panel TUI; print final box once")
    ap.add_argument("--width", type=int, default=0, help="Override dashboard width (default: auto)")
    ap.add_argument("--tty", action="store_true", help="Mirror live dual-panel output to physical console (/dev/tty1)")
    ap.add_argument("--tty-dev", default="/dev/tty1", help="Console device path when --tty is set")
    ap.add_argument("--report-dir", default="./a100-verify-reports", help="Directory for logs & CSV (default: ./a100-verify-reports)")
    ap.add_argument("--off", action="store_true", help="Power off host automatically if final verdict is PASS")
    args = ap.parse_args()

    stdout_is_tty = sys.stdout.isatty()
    color_on = (not args.no_color) and (stdout_is_tty or args.tty)
    ui = DashboardRenderer(
        stdout_is_tty=stdout_is_tty,
        tty_dev=(args.tty_dev if args.tty else ""),
        color_on=color_on,
        plain=args.plain,
        width_override=args.width,
    )
    st = DashboardState(0 if args.info else args.burn, report_dir=args.report_dir)
    try:
        return _run(args, st, ui)
    finally:
        ui.close()


def _run(args, st: DashboardState, ui: DashboardRenderer) -> int:
    # Stage 1: Identity, NVLink, BAR0, Media, MIG
    t1 = time.monotonic()
    st.stages["1"][0] = "RUN"
    st.active_task = "Probing nvidia-smi, CUDA, NVLink, BAR0..."
    st.add_event("Stage 1: probing hardware & BAR0")
    ui.render(st)

    try:
        st.smi = parse_nvidia_smi_csv(args.gpu)
        st.bdf = normalize_bdf(st.smi["pci.bus_id"])
        st.smi_q = parse_extended_smi_q(args.gpu)
        st.sys_info = probe_system_and_driver_stack()
        st.subsys, st.bar1 = probe_lspci_bar1(st.bdf)
        st.cuda_info = probe_cuda_and_nvdec(args.gpu)
        st.nvlink = probe_nvlink(args.gpu)
        st.bar0 = probe_bar0_registers(st.bdf)

        # Initialize live telemetry baseline
        st.live_gpu_temp = parse_float(st.smi.get("temperature.gpu"), 0.0)
        st.live_mem_temp = parse_float(st.smi.get("temperature.memory"), 0.0)
        st.live_pwr = parse_float(st.smi.get("power.draw"), 0.0)
        st.live_pwr_cap = parse_float(st.smi.get("power.limit"), 300.0)
        st.live_sm_clk = parse_float(st.smi.get("clocks.current.sm"), 0.0)
        st.live_sm_max = parse_float(st.smi.get("clocks.max.sm"), 1410.0)
        st.live_mem_clk = parse_float(st.smi.get("clocks.current.memory"), 0.0)
        st.live_mem_max = parse_float(st.smi.get("clocks.max.memory"), 1512.0)
        st.live_pstate = st.smi.get("pstate", "P0")
        st.live_throttle = decode_throttle(st.smi.get("clocks_event_reasons.active", "0x0"))
        st.live_slow_temp = parse_float(st.smi_q.get("GPU Slowdown Temp"), 89.0)
        st.live_shut_temp = parse_float(st.smi_q.get("GPU Shutdown Temp"), 92.0)

        st.active_task = "Testing MIG toggle & kernel audit..."
        ui.render(st)
        st.mig_str, st.mig_ok = probe_mig(args.gpu, args.no_mig or args.info)
        st.xid_str, st.xid_ok = check_dmesg_xid_aer()
    except Exception as e:
        st.stages["1"] = ["FAIL", time.monotonic() - t1]
        st.status = "FAIL"
        st.active_task = f"FATAL: {e}"
        st.add_event(f"FATAL: {e}")
        ui.render(st, force=True)
        return 1

    bar0_ecc_ok = True
    if "fbpa_41" in st.bar0:
        bar0_ecc_ok = (st.bar0["fbpa_41"] == st.bar0["fbpa_total"]) and (st.bar0["l2_b15"] == 1) and (st.bar0["dram_b16"] == 1)

    pre_ok = (
        st.cuda_info["sm"] >= 108
        and st.cuda_info["ecc_enabled"] == 1
        and st.smi["ecc.errors.uncorrected.volatile.total"] in ("0", "[N/A]")
        and st.mig_ok
        and bar0_ecc_ok
    )
    st.stages["1"] = ["PASS" if pre_ok else "FAIL", time.monotonic() - t1]
    st.overall_pct = 20.0
    st.add_event(f"ID OK: {st.smi['serial']} ({st.cuda_info['sm']} SM)")
    ui.render(st)

    if args.info:
        st.stages["2"] = ["SKIP", 0.0]
        st.stages["3"] = ["SKIP", 0.0]
        st.stages["4"] = ["SKIP", 0.0]
        st.gemm_gate = ("SKIP", "--info mode")
        st.hbm_gate = ("SKIP", "--info mode")
        st.burn_gate = ("SKIP", "--info mode")
        st.overall_pct = 100.0
        st.active_task = "Completed (--info)"
        st.status = "PASS (INFO)" if pre_ok else "FAIL (INFO)"
        ui.render(st, force=True)
        return 0 if pre_ok else 2

    rates, gemm_ok = run_gemm_suite(st, ui, args.gpu, st.cuda_info["sm"])
    if args.no_hbm:
        st.hbm_alloc = "SKIPPED (--no-hbm)"
        st.hbm_gate = ("SKIP", "Skipped")
        st.stages["3"] = ["SKIP", 0.0]
        hbm_res, hbm_ok = {"hbm_gib": 0.0, "avg_bw": 0.0, "bad_blocks": 0}, True
    else:
        hbm_res, hbm_ok = run_hbm_full_verify(st, ui, args.gpu)

    burn_res, burn_ok = run_timed_burn(st, ui, args.gpu, args.burn, st.cuda_info["cuda_vram_mib"])

    # Post-test ECC & dmesg audit
    st.active_task = "Running post-test ECC & dmesg audit..."
    ui.render(st)
    st.post_smi = parse_nvidia_smi_csv(args.gpu)
    post_q = parse_extended_smi_q(args.gpu)
    st.post_remap = post_q["remapper"]
    st.xid_str, st.xid_ok = check_dmesg_xid_aer()

    ecc_post_ok = (
        st.post_smi["ecc.errors.uncorrected.volatile.total"] == "0"
        and st.post_smi["ecc.errors.uncorrected.aggregate.total"] == "0"
        and st.post_remap["Uncorrectable Error"] in ("0", "N/A")
        and st.post_remap["Failure"] in ("No", "N/A")
    )
    all_ok = pre_ok and gemm_ok and hbm_ok and burn_ok and ecc_post_ok and st.xid_ok
    st.overall_pct = 100.0
    st.status = "ALL PASS" if all_ok else "FAIL"
    st.active_task = "Complete" if all_ok else "Completed with failures"

    # Archive TXT + CSV before final render so footer shows exact path
    os.makedirs(args.report_dir, exist_ok=True)
    sn_safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", st.smi["serial"] or "UNKNOWN")
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    txt_path = os.path.join(args.report_dir, f"{sn_safe}_{stamp}.txt")
    st.report_path = txt_path
    st.add_event(f"FINAL: {st.status}")

    # Final render (leaves completed dual-panel dashboard permanently on screen)
    ui.render(st, force=True)

    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(ui.last_lines) + "\n")

    if args.plain or (not ui.live_stdout):
        print(f"Saved report -> {txt_path}", flush=True)

    csv_path = os.path.join(args.report_dir, "summary.csv")
    write_header = not os.path.exists(csv_path)
    nvdec_csv = f"{st.cuda_info['nvdec']}x NVDEC" if st.cuda_info.get("nvdec") is not None else "N/A"
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(["timestamp", "serial", "model", "sm", "vram", "vbios", "pcie", "nvdec", "mig", "fp64_tf", "fp32_tf", "bf16_tf", "hbm_bw_gbs", "hbm_bad_blocks", "max_temp_c", "max_mem_c", "max_pwr_w", "xid_aer", "verdict", "report_file"])
        w.writerow([
            st.start_wall, st.smi["serial"], st.smi["name"], st.cuda_info["sm"], st.smi["memory.total"], st.smi["vbios_version"],
            f"Gen{st.smi['pcie.link.gen.current']}x{st.smi['pcie.link.width.current']}", nvdec_csv, st.mig_str,
            f"{rates['FP64']:.2f}", f"{rates['FP32']:.2f}", f"{rates['BF16']:.2f}",
            f"{hbm_res['avg_bw']:.2f}", hbm_res["bad_blocks"],
            burn_res["max_temp"], burn_res["max_mem_temp"], burn_res["max_power"], st.xid_str,
            "PASS" if all_ok else "FAIL", txt_path,
        ])

    if all_ok and args.off:
        time.sleep(3)
        subprocess.run(["systemctl", "poweroff"], check=False)

    return 0 if all_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
