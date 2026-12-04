#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RTK 静态数据下载器 —— Python 直连版（原创实现）

借鉴 RTK数据下载器_1.1.apk 的 HTTP 协议思路，用纯 Python 标准库重写：
直接跟仪器的 HTTP 服务通信（HTTP Basic 认证），无需 UI 自动化、无需 ROOT、
不依赖 Auto.js，也不修改原 APK。

支持三种模式（与原 App 一致）：
  1) single   逐个下载 .dat
  2) package  批量打包下载（仪器端 tar 打包，本地解包）
  3) convert  转换后下载 RINEX（发起转换 + 轮询进度 + 下载结果）

零第三方依赖：仅用 urllib / re / tarfile 等标准库。
用法：
  python3 rtk_download.py --host 192.168.10.1 --user admin --pass password --day 20261118 --mode convert
  python3 rtk_download.py --config config.json
"""

import argparse
import base64
import io
import json
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

APP_NAME = "RTK 静态数据下载器 (Python 直连版)"

# ------------------------- 日志 -------------------------
def log(msg):
    print("[RTK] " + str(msg), flush=True)

def progress(cur, total, tag=""):
    if total <= 0:
        return
    pct = min(100, int(cur * 100 / total))
    bar = "#" * (pct // 2) + "-" * (50 - pct // 2)
    sys.stdout.write("\r[RTK] %s [%s] %d%% (%d/%d)" % (tag, bar, pct, cur, total))
    sys.stdout.flush()
    if cur >= total:
        sys.stdout.write("\n")

# ------------------------- 客户端 -------------------------
class RTKClient:
    def __init__(self, host, user, passwd, timeout=240, retries=2):
        base = host.strip().rstrip("/")
        if not re.match(r"^https?://", base):
            base = "http://" + base
        self.base = base
        self.user = user
        self.passwd = passwd
        self.timeout = timeout
        self.retries = retries
        token = base64.b64encode(("%s:%s" % (user, passwd)).encode()).decode()
        self.headers = {
            "Authorization": "Basic " + token,
            "User-Agent": "RTK-Python/1.0",
        }

    def _request(self, path, timeout=None, binary=False):
        """发起 GET。返回 (code, text_or_bytes)。"""
        url = self.base + path
        last = None
        for attempt in range(self.retries + 1):
            try:
                req = urllib.request.Request(url, headers=self.headers)
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                    data = r.read()
                    code = r.getcode()
                    return code, (data if binary else data.decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                return e.code, (e.read() if binary else "")
            except Exception as e:  # noqa
                last = e
                if attempt < self.retries:
                    time.sleep(0.5)
        log("请求失败 %s : %s" % (url, last))
        return 0, b"" if binary else ""

    def get_text(self, path, timeout=None):
        return self._request(path, timeout, binary=False)

    def get_bytes(self, path, timeout=None):
        return self._request(path, timeout, binary=True)

    # ---- 业务接口 ----
    def device_info(self):
        code, text = self.get_text("/config/device.xml", timeout=20)
        if code == 0:
            raise RuntimeError("连不上仪器 %s，请检查 WiFi / 地址" % self.base)
        if code == 401:
            raise RuntimeError("账号或密码错误")
        if code != 200:
            raise RuntimeError("仪器返回错误码 %s" % code)
        info = {}
        for k in ("MODEL", "SERIAL", "FIRMWARE_VER", "OS_VER", "MANUFACTURE_DATE"):
            m = re.search(r"<%s>([\s\S]*?)</%s>" % (k, k), text, re.I)
            if m:
                info[k] = m.group(1).strip()
        return info

    def file_list(self):
        """解析 /download_raw.php 的 HTML 文件列表。"""
        code, page = self.get_text("/download_raw.php", timeout=60)
        if code != 200:
            raise RuntimeError("读取文件列表失败（code=%s）" % code)
        files = []
        row_re = re.compile(
            r"""<tr[^>]*>\s*<td[^>]*>\s*<input[^>]*name=["']dfile\[\]["'][^>]*value=["']([^"']+)["'][^>]*>\s*</td>(.*?)</tr>""",
            re.I | re.S)
        cell_re = re.compile(r"<td[^>]*>(.*?)</td>", re.I | re.S)
        tag_re = re.compile(r"<[^>]+>")
        date_re = re.compile(r"\d{4}-\d{2}-\d{2}")
        for m in row_re.finditer(page):
            name = m.group(1)
            cells = [tag_re.sub("", c.group(1)).replace("\u00a0", "").strip()
                     for c in cell_re.finditer(m.group(2))]
            if len(cells) < 3:
                continue
            # 按内容识别，而非固定列号（兼容不同固件的列差异）
            size = 0.0
            for c in cells:
                if re.match(r"^[\d.]+$", c):
                    size = float(c)
                    break
            dates = [c for c in cells if date_re.search(c)]
            start = dates[0] if len(dates) >= 1 else ""
            end = dates[1] if len(dates) >= 2 else ""
            day = start[:10] if len(start) >= 10 else ""
            files.append({"name": name, "size": size, "start": start, "end": end, "day": day})
        return files

    def download_file(self, name, outpath):
        """下载单个文件到 outpath。返回 True/False。"""
        enc = urllib.parse.quote(name)
        code, data = self.get_bytes("/record/" + enc)
        if code != 200 or not data:
            log("  下载失败 %s (code=%s)" % (name, code))
            return False
        os.makedirs(os.path.dirname(os.path.abspath(outpath)), exist_ok=True)
        with open(outpath, "wb") as f:
            f.write(data)
        return True

    def download_tar(self, names, outdir):
        """批量打包下载：GET downloadfile.php?file=a,b,c，解包到 outdir。返回解包数量。"""
        q = ",".join(urllib.parse.quote(n) for n in names)
        code, data = self.get_bytes("/downloadfile.php?file=" + q)
        if code != 200 or not data:
            log("  打包下载失败 (code=%s)" % code)
            return 0
        os.makedirs(outdir, exist_ok=True)
        return untar(data, outdir)

    def convert(self, dat, rinex_ver, compress, center, logfile, timeout=30):
        """发起转换，返回 (输出文件名 或 None)。"""
        base = re.sub(r"\.dat$", "", dat, flags=re.I)
        fmt = "_" + compress + "_" + rinex_ver + ("_CENTER" if center else "")
        path = ("/convertfile.php?filename=" + urllib.parse.quote(dat)
                + "&logfile=" + urllib.parse.quote(logfile)
                + "&format=" + urllib.parse.quote(fmt))
        code, text = self.get_text(path, timeout=timeout)
        if code != 200 or not text.strip():
            log("  转换启动失败 %s" % dat)
            return None
        return text.strip().rstrip("/").split("/")[-1]

    def poll_convert(self, logfile, tries=150, interval=0.8):
        enc = urllib.parse.quote(logfile)
        for _ in range(tries):
            code, text = self.get_text("/realtime/realtmp/" + enc, timeout=15)
            up = text.upper()
            if "SUCCESS" in up:
                return True
            if "ERROR" in up:
                return False
            time.sleep(interval)
        return False

# ------------------------- 工具 -------------------------
def untar(data, outdir):
    """自动识别 tar / tar.gz / tgz / zip 并解包，返回文件数。"""
    count = 0
    try:
        if data[:2] == b"PK":  # zip
            import zipfile
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = [n for n in z.namelist() if not n.endswith("/")]
                z.extractall(outdir)
                count = len(names)
        else:  # tar / tar.gz / tgz（r:* 自动识别压缩）
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as t:
                members = [m for m in t.getmembers() if m.isfile()]
                t.extractall(outdir)
                count = len(members)
        return count
    except Exception as e:
        log("  解包失败：%s（原始字节已保存为 download_failed.bin）" % e)
        with open(os.path.join(outdir, "download_failed.bin"), "wb") as f:
            f.write(data)
        return 0

def norm_day(s):
    return re.sub(r"[-/.]", "", str(s or ""))

def parse_day(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    if re.match(r"^\d{8}$", raw):
        return raw
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw.replace("-", "")
    log("日期格式无法识别：%s（应为 20261118 或 2026-11-18）" % raw)
    return None

def safe_name(name):
    return os.path.basename(str(name).replace("\\", "/"))

# ------------------------- 主流程 -------------------------
def main():
    # 默认值：命令行未显式给出、且配置文件也未定义时采用
    DEFAULTS = {
        "host": "192.168.10.1", "user": "admin", "passwd": "password",
        "day": "", "type": "all", "mode": "single", "rinex_ver": "RINEX302",
        "compress": "ZIP", "center": True, "skip": True, "date_subdir": True,
        "out": "RTK静态数据", "timeout": 240,
    }
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--host", help="仪器地址，如 192.168.10.1")
    ap.add_argument("--user", help="账号")
    ap.add_argument("--passwd", help="密码")
    ap.add_argument("--day", help="日期筛选，如 20261118；留空=全部")
    ap.add_argument("--type", choices=["all", "dat", "rinex", "log"], help="文件类型筛选")
    ap.add_argument("--mode", choices=["single", "package", "convert"], help="下载模式")
    ap.add_argument("--rinex-ver", choices=["RINEX302", "RINEX304", "RINEX210"])
    ap.add_argument("--compress", choices=["ZIP", "GZ", "TZ"])
    ap.add_argument("--center", dest="center", action="store_true", default=None,
                    help="写入相位中心/天线高")
    ap.add_argument("--no-center", dest="center", action="store_false",
                    help="不写入相位中心/天线高")
    ap.add_argument("--skip", dest="skip", action="store_true", default=None,
                    help="跳过已存在文件")
    ap.add_argument("--no-skip", dest="skip", action="store_false", help="不跳过已存在文件")
    ap.add_argument("--date-subdir", dest="date_subdir", action="store_true", default=None,
                    help="按采集日期建子文件夹")
    ap.add_argument("--no-date-subdir", dest="date_subdir", action="store_false",
                    help="不建日期子文件夹")
    ap.add_argument("--out", help="保存根目录")
    ap.add_argument("--timeout", type=int, help="单次请求超时(秒)")
    ap.add_argument("--list-only", action="store_true", help="只列文件不下载")
    ap.add_argument("--config", help="JSON 配置文件路径（命令行参数覆盖配置文件）")
    args = ap.parse_args()

    # 优先级：命令行显式 > 配置文件 > 默认值
    cfg = dict(DEFAULTS)
    if args.config:
        with open(args.config, "r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        for k in DEFAULTS:
            if k in user_cfg:
                cfg[k] = user_cfg[k]
    for k in DEFAULTS:
        v = getattr(args, k)
        if v is not None:
            cfg[k] = v

    log("=== %s ===" % APP_NAME)
    client = RTKClient(cfg["host"], cfg["user"], cfg["passwd"], timeout=cfg["timeout"])

    # 1) 连接
    log("连接仪器 %s ..." % cfg["host"])
    try:
        info = client.device_info()
    except Exception as e:
        log("连接失败：%s" % e)
        return 1
    log("设备：%s | 序列号 %s | 固件 %s" % (
        info.get("MODEL", "?"), info.get("SERIAL", "-"), info.get("FIRMWARE_VER", "-")))

    # 2) 文件列表
    files = client.file_list()
    log("共发现 %d 个文件" % len(files))

    # 3) 筛选
    day = parse_day(cfg.get("day"))
    ftype = cfg.get("type", "all")
    targets = []
    for f in files:
        l = f["name"].lower()
        if ftype == "dat" and not l.endswith(".dat"): continue
        if ftype == "rinex" and "rinex" not in l: continue
        if ftype == "log" and not l.endswith(".log"): continue
        if day and day not in norm_day(f["day"]): continue
        targets.append(f)

    log("筛选后待处理：%d 个（类型=%s，日期=%s）" % (
        len(targets), ftype, day or "全部"))

    if args.list_only:
        log("--- 文件列表（前 50）---")
        for f in targets[:50]:
            log("  %-40s %8.2f MB  %s" % (f["name"], f["size"], f["start"] or "-"))
        if len(targets) > 50:
            log("  ... 还有 %d 个" % (len(targets) - 50))
        return 0

    if not targets:
        log("没有符合条件的文件，退出")
        return 0

    outdir = cfg.get("out", "RTK静态数据")
    mode = cfg.get("mode", "single")
    ok = skip = fail = 0

    # ---- 模式 1：逐个下载 ----
    if mode == "single":
        for i, f in enumerate(targets):
            name = f["name"]
            sub = f["day"] if cfg.get("date_subdir", True) and f["day"] else ""
            dest = os.path.join(outdir, sub, safe_name(name))
            if cfg.get("skip", True) and os.path.exists(dest):
                skip += 1
                log("(%d/%d) 跳过已存在：%s" % (i + 1, len(targets), name))
                continue
            log("(%d/%d) 下载 %s" % (i + 1, len(targets), name))
            if client.download_file(name, dest):
                ok += 1
                log("  已保存 → %s" % dest)
            else:
                fail += 1
            progress(i + 1, len(targets), "逐个下载")

    # ---- 模式 2：批量打包 ----
    elif mode == "package":
        todo = []
        for f in targets:
            name = f["name"]
            sub = f["day"] if cfg.get("date_subdir", True) and f["day"] else ""
            dest_dir = os.path.join(outdir, sub)
            dest = os.path.join(dest_dir, safe_name(name))
            if cfg.get("skip", True) and os.path.exists(dest):
                skip += 1
                continue
            todo.append(name)
        log("打包下载 %d 个（已跳过 %d 个已存在）" % (len(todo), skip))
        batch = 60
        for i in range(0, len(todo), batch):
            part = todo[i:i + batch]
            log("第 %d 批，%d 个文件..." % (i // batch + 1, len(part)))
            n = client.download_tar(part, outdir)
            if n > 0:
                ok += n
                log("  本批解包 %d 个文件" % n)
            else:
                fail += len(part)
            progress(min(i + batch, len(todo)), len(todo), "打包下载")
        # 打包模式若启用日期子目录，包内文件平铺在 outdir，这里给出提示
        if cfg.get("date_subdir", True):
            log("提示：打包模式解包到根目录 %s（仪器 tar 包内不含日期层级）" % outdir)

    # ---- 模式 3：转换后下载 RINEX ----
    elif mode == "convert":
        dat_files = [f for f in targets if f["name"].lower().endswith(".dat")]
        if not dat_files:
            log("转换模式只能处理 .dat 文件，没有可处理项")
            return 1
        log("转换 %d 个 .dat（%s / %s / 相位中心=%s）" % (
            len(dat_files), cfg["rinex_ver"], cfg["compress"], cfg["center"]))
        for i, f in enumerate(dat_files):
            name = f["name"]
            base = re.sub(r"\.dat$", "", name, flags=re.I)
            logfile = base + "_PCT"
            sub = f["day"] if cfg.get("date_subdir", True) and f["day"] else ""

            out_name = client.convert(name, cfg["rinex_ver"], cfg["compress"],
                                      cfg["center"], logfile)
            if not out_name:
                fail += 1
                progress(i + 1, len(dat_files), "转换下载")
                continue
            log("(%d/%d) 转换完成：%s → 等待就绪..." % (i + 1, len(dat_files), out_name))
            if not client.poll_convert(logfile):
                fail += 1
                log("  转换失败/超时：%s" % name)
                progress(i + 1, len(dat_files), "转换下载")
                continue

            dest = os.path.join(outdir, sub, safe_name(out_name))
            if cfg.get("skip", True) and os.path.exists(dest):
                skip += 1
                log("  跳过已存在：%s" % out_name)
            elif client.download_file(out_name, dest):
                ok += 1
                log("  已保存 → %s" % dest)
            else:
                fail += 1
            progress(i + 1, len(dat_files), "转换下载")

    log("")
    log("=== 完成：成功 %d | 跳过 %d | 失败 %d ===" % (ok, skip, fail))
    log("保存位置：%s" % os.path.abspath(outdir))
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("用户中断")
        sys.exit(130)
