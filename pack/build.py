# -*- coding: utf-8 -*-
"""把 input-tracker 打包成 Windows 免安装目录。

**不用 PyInstaller**。PyInstaller 会把解释器、源码、依赖全塞进一个
自解压 exe，体积 20MB 起、启动时要解压到 %TEMP%，且大量恶意样本用同一
套引导代码——杀软按"引导特征 + 无签名"命中，误报率高。这里改成把
**官方嵌入式 Python** 原样摊在目录里，程序是一个普通 .py 文件，由
pythonw.exe 直接执行：没有任何自解压、没有打包引导、没有单文件本体。

用法（用哪个解释器跑，就按哪个版本打包）：

    python pack/build.py                 # 产出 dist/InputTracker/
    python pack/build.py --zip           # 另外打一个 zip
    python pack/build.py --slim          # 顺带裁剪标准库压缩包
    python pack/build.py --offline       # 只用 pack/cache 里的解释器包

产物结构（与 src/main.py 的路径推导一致：ROOT = src 的父目录）：

    dist/InputTracker/
        python/                 嵌入式解释器，自带，不读系统环境变量
            python.exe          控制台版，给 --probe / --report 用
            pythonw.exe         无窗口版，托盘常驻用这个
            python310.zip       标准库
            python310._pth      已改写：加 Lib\\site-packages + import site
            Lib/site-packages/  pystray / Pillow / six
        app/
            src/                源码
            data/ logs/ reports/ config.json   首次运行自动生成
        InputTracker.cmd        启动托盘
        Report.cmd              生成并打开当天图表
        README.txt              给收到的人看
"""

import argparse
import os
import shutil
import subprocess
import sys
import unicodedata
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent          # pack/
ROOT = HERE.parent                              # 仓库根
CACHE = HERE / "cache"
REQ = HERE / "requirements.txt"
DEFAULT_OUT = ROOT / "dist" / "InputTracker"

# 嵌入式包只发布到 python.org，没有国内镜像；体积 ~8.6MB，下过一次就进缓存
EMBED_URL = "https://www.python.org/ftp/python/{v}/python-{v}-embed-amd64.zip"

# 标准库压缩包里确定用不到的顶层包。**不放自己的模块、unittest、
# email/smtplib、socket、encodings**：logging.handlers 顶层 import smtplib，
# smtplib 又要 email 和 socket，删了会在 import logging.handlers 时就炸。
SLIM_PACKAGES = {
    "test", "idlelib", "tkinter", "lib2to3", "distutils", "ensurepip",
    "pydoc_data", "msilib", "curses", "turtledemo", "__phello__",
}

# 只给体积报告分组用


def say(msg=""):
    print(msg, flush=True)


def fail(msg):
    say("失败：" + msg)
    raise SystemExit(1)


# --------------------------------------------------------------------------
# 1. 工具链检查
# --------------------------------------------------------------------------
def host_version():
    """构建机 = 目标机。pip 装 wheel 时按**运行 pip 的解释器**决定 ABI tag，
    用 3.13 跑出 3.13 的 Pillow，塞进 3.10 解释器里必然 ImportError。"""
    v = sys.version_info
    if os.name != "nt":
        fail("这个脚本只在 Windows 上打包（需要 amd64 embed 包与 pythonw.exe）")
    if v.major != 3 or v.minor < 8:
        fail("需要 Python 3.8+ 作为构建机，当前 %d.%d" % (v.major, v.minor))
    version = "%d.%d.%d" % (v.major, v.minor, v.micro)
    say("构建机    : %s" % sys.executable)
    say("目标版本  : CPython %s (amd64)" % version)
    return version


# --------------------------------------------------------------------------
# 2. 取嵌入式包（下载或缓存）
# --------------------------------------------------------------------------
def fetch_embed(version, offline):
    dst = CACHE / ("python-%s-embed-amd64.zip" % version)
    if dst.is_file():
        say("解释器包  : 缓存 %s" % dst)
        return dst
    if offline:
        fail("缓存里没有 %s，去掉 --offline 再跑一次" % dst.name)

    url = EMBED_URL.format(v=version)
    CACHE.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    say("解释器包  : 下载 %s" % url)
    try:
        with urllib.request.urlopen(url, timeout=180) as resp, open(tmp, "wb") as fh:
            shutil.copyfileobj(resp, fh)
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        fail("下载失败（%r）。可手动下载后放到 %s" % (exc, dst))
    tmp.replace(dst)
    say("            %s  %.1f MB" % (dst.name, dst.stat().st_size / 1048576))
    return dst


def unpack_embed(zip_path, py_dir):
    py_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(py_dir)
    if not (py_dir / "python.exe").is_file():
        fail("解压后没有 python.exe，压缩包可能不完整")
    # python.cat 是签名的目录文件，只在安装器校验时用；留着白占 300KB
    (py_dir / "python.cat").unlink(missing_ok=True)


def rewrite_pth(py_dir):
    """嵌入式包默认 `_pth` 里没有 site-packages，也不 import site，
    等于把 `sys.path` 锁死在 zip + 当前目录，pip 装什么都 import 不到。"""
    found = sorted(py_dir.glob("python3*._pth"))
    if len(found) != 1:
        fail("期望 1 个 ._pth，实际找到 %d 个" % len(found))
    pth = found[0]
    stdlib = pth.read_text(encoding="utf-8").splitlines()[0].strip()   # python310._pth
    pth.write_text(
        "\r\n".join([
            stdlib,
            ".",
            r"Lib\site-packages",
            "import site",
            "",
        ]),
        encoding="utf-8", newline="",
    )
    return pth


def slim_stdlib(py_dir):
    """重打包标准库 zip，去掉确定用不到的包。默认不做：省不到 1MB，
    却要为"某个间接 import"担风险，需要 --slim 显式要求。"""
    zips = sorted(py_dir.glob("python3*.zip"))
    if not zips:
        fail("找不到标准库压缩包")
    target = zips[0]
    before = target.stat().st_size
    tmp = target.with_name(target.name + ".new")

    removed = []
    with zipfile.ZipFile(target) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, 6) as dst:
        for info in src.infolist():
            top = info.filename.split("/")[0]
            if top in SLIM_PACKAGES:
                if top not in removed:
                    removed.append(top)
                continue
            dst.writestr(info, src.read(info.filename))
    tmp.replace(target)
    say("裁剪标准库: 移除 %s，%.2f → %.2f MB"
        % (", ".join(sorted(removed)) or "（无）",
           before / 1048576, target.stat().st_size / 1048576))


# --------------------------------------------------------------------------
# 3. 装依赖
# --------------------------------------------------------------------------
def install_deps(py_dir):
    site = py_dir / "Lib" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "pip", "install",
        "-r", str(REQ),
        "--target", str(site),
        "--upgrade",
        "--only-binary=:all:",          # 不允许现场编译，免得装出半成品
        "--no-warn-script-location",
        "--disable-pip-version-check",
    ]
    pins = [ln.strip() for ln in REQ.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")]
    say("依赖      : %s" % ", ".join(pins))
    done = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if done.returncode != 0:
        say(done.stdout[-2000:])
        say(done.stderr[-2000:])
        fail("pip install 失败（退出码 %d）" % done.returncode)
    for name in ("pystray", "PIL"):
        if not (site / name).is_dir():
            fail("site-packages 里没有 %s" % name)
    # pip 会带进来 __pycache__ 和 *.dist-info，都保留：前者加快启动，
    # 后者是许可证与版本信息，删了不合规。


# --------------------------------------------------------------------------
# 4. 放源码 + 启动器
# --------------------------------------------------------------------------
def copy_src(out):
    """保持 src/ 这一层：main.py 用 `ROOT = dirname(HERE)` 推 data/logs/
    config.json，目录结构一动，程序就会把数据写到别处。"""
    src_dst = out / "app" / "src"

    def ignore(dirpath, names):
        skip = {n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))}
        return skip

    shutil.copytree(ROOT / "src", src_dst, ignore=ignore)
    # 测试留在包里：纯离线、不发输入，用户能自己 `python.exe
    # app\src\main.py --test` 验一遍环境，比"相信我"有用。
    return src_dst


LAUNCHER = """@echo off
rem input-tracker: launch the tray and return. No console stays open.
setlocal
pushd "%~dp0"
start "" "python\\pythonw.exe" "app\\src\\main.py"
popd
endlocal
"""

REPORT_LAUNCHER = """@echo off
rem input-tracker: render today's report and open it in the default browser.
setlocal
pushd "%~dp0"
"python\\python.exe" "app\\src\\main.py" --report
popd
endlocal
pause
"""

README = """input-tracker - 键鼠行为统计（Windows 免安装）
================================================

启动
    双击 InputTracker.cmd。托盘区出现图标即开始统计。
    程序只累计次数，不记录任何按键内容、窗口标题、屏幕画面。

看数据
    右键托盘图标
      「查看图表」      用默认浏览器打开当天图表（每次覆盖同一份 report.html）
      「打开数据目录」  app\\data 下的 CSV，一天一行

设置
    右键菜单「分时段统计」，默认关闭。打开后按 15 分钟切桶，能看出作息分布。

退出
    右键图标 -> 退出。直接关掉黑窗口不等于退出，程序在托盘里活着。

目录说明
    app\\data\\         采集结果
    app\\logs\\         运行日志，出问题先看这里
    app\\reports\\      图表 HTML
    app\\config.json    配置，程序退出时才写完整

不需要联网，不写注册表，不装服务，不申请管理员权限。
删掉整个文件夹即彻底卸载，没有残留。

第一次运行如果弹出「Windows 已保护你的电脑」（SmartScreen），那是
"这个 exe 没有数字签名"的常规提示，不是病毒告警。点「更多信息」->
「仍要运行」即可。程序本体是 python.exe，签名库来自 python.org，
没有经过任何二次打包或加壳。
"""


def write_text(path, text, encoding="utf-8", newline="\r\n"):
    with open(path, "w", encoding=encoding, newline=newline) as fh:
        fh.write(text)


def write_launchers(out):
    # .cmd 用 ASCII + CRLF：中文注释在 GBK 控制台下会变乱码甚至截断命令
    write_text(out / "InputTracker.cmd", LAUNCHER, "ascii")
    write_text(out / "Report.cmd", REPORT_LAUNCHER, "ascii")
    # 记事本要 BOM 才认 UTF-8（老版本会按 GBK 读成乱码）
    write_text(out / "README.txt", README, "utf-8-sig")


# --------------------------------------------------------------------------
# 5. 自检：真的跑起来才算打包成功
# --------------------------------------------------------------------------
def _run(cmd, timeout=120):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)         # 别让构建机的环境干扰子进程
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=timeout)


def verify(out):
    py = out / "python" / "python.exe"
    main_py = out / "app" / "src" / "main.py"

    say("自检 1/2  : 导入")
    code = (
        "import sys, os;"
        "sys.path.insert(0, os.path.abspath(r'{src}'));"
        "import core, platform_win, report;"
        "from ui import tray;"
        "import PIL, pystray;"
        "print('OK tray=%s pillow=%s pystray=%s' % "
        "(tray.available(), PIL.__version__, pystray.__name__))"
    ).format(src=str(out / "app" / "src"))
    done = _run([str(py), "-c", code])
    if done.returncode != 0 or "OK" not in done.stdout:
        say((done.stdout or "") + (done.stderr or ""))
        fail("打包后的解释器 import 失败（见上）")
    say("            " + done.stdout.strip())

    say("自检 2/2  : main.py --probe")
    done = _run([str(py), str(main_py), "--probe"])
    if done.returncode != 0:
        say((done.stdout or "") + (done.stderr or ""))
        fail("--probe 退出码 %d" % done.returncode)
    body = (done.stdout or "").strip()
    for must in ("已装配", "mouse", "keyboard"):
        if must not in body:
            say(body)
            fail("--probe 输出里没有 %r，模块没装配上" % must)
    for line in body.splitlines():
        if any(k in line for k in ("屏幕", "换算", "已装配", "Raw Input")):
            say("            " + line.strip())


# --------------------------------------------------------------------------
# 6. 体积与收尾
# --------------------------------------------------------------------------
def dir_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def _pad(text, width=26):
    """中文字占两列，%-22s 按字符数补空格会错位，得按显示宽度算。"""
    used = sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)
    return text + " " * max(0, width - used)


def report_size(out, slim):
    """分组必须互斥：python/ 里还装着 site-packages，直接相加会把依赖算两遍。"""
    site = out / "python" / "Lib" / "site-packages"
    site_total = dir_size(site)
    interpreter = dir_size(out / "python") - site_total
    app = dir_size(out / "app")
    total = dir_size(out)
    launcher = total - interpreter - app - site_total

    say("")
    say("体积（解压后）")
    say("    %s %7.2f MB" % (_pad("解释器（不含依赖）"), interpreter / 1048576))
    say("    %s %7.2f MB" % (_pad("源码 app/"), app / 1048576))
    say("    %s %7.2f MB" % (_pad("依赖 site-packages"), site_total / 1048576))

    entries = []
    for name in sorted(os.listdir(site)) if site.is_dir() else []:
        path = site / name
        try:
            size = dir_size(path) if path.is_dir() else path.stat().st_size
        except OSError:
            continue
        entries.append((name, size))
    entries.sort(key=lambda item: -item[1])

    minor_count, minor_bytes = 0, 0
    for name, size in entries:
        if size < 128 * 1024:
            minor_count += 1
            minor_bytes += size
            continue
        say("        %s %7.2f MB" % (_pad(name, 22), size / 1048576))
    if minor_count:
        say("        %s %7.2f MB" % (_pad("其他 %d 项" % minor_count, 22),
                                     minor_bytes / 1048576))
    if launcher > 0:
        say("    %s %7.2f MB" % (_pad("启动器/说明"), launcher / 1048576))
    say("    %s %7.2f MB" % (_pad("合计"), total / 1048576))
    if not slim:
        say("    --slim 只裁标准库 zip（约 0.8 MB）；DLL 未裁，见脚本注释")


def clean_runtime(out):
    """自检真的跑了一遍 --probe，于是 data/ logs/ 被建出来、日志里落了一条。
    分发物要停在"还没人用过"的状态，否则对方以为是别人的数据。"""
    removed = []
    for rel in ("app/data", "app/logs", "app/reports"):
        path = out / rel
        if path.exists():
            shutil.rmtree(path)
            removed.append(rel)
    cfg = out / "app" / "config.json"
    if cfg.exists():
        cfg.unlink()
        removed.append("app/config.json")
    say("清理      : %s" % (", ".join(removed) if removed else "无残留"))


def make_zip(out):
    import time
    stamp = time.strftime("%Y%m%d")
    base = out.parent / ("%s-win64-%s" % (out.name, stamp))
    archive = shutil.make_archive(str(base), "zip", root_dir=str(out.parent),
                                  base_dir=out.name)
    say("")
    say("压缩包    : %s  %.1f MB" % (archive, os.path.getsize(archive) / 1048576))
    return archive


# --------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(description="打包 input-tracker 为免安装目录")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录")
    parser.add_argument("--offline", action="store_true", help="只用缓存里的解释器包")
    parser.add_argument("--slim", action="store_true", help="裁剪标准库（有风险）")
    parser.add_argument("--zip", action="store_true", help="额外打出 zip")
    parser.add_argument("--no-verify", action="store_true", help="跳过启动自检")
    args = parser.parse_args(argv)

    out = Path(args.out).resolve()
    version = host_version()
    say("输出      : %s" % out)

    zip_path = fetch_embed(version, args.offline)

    if out.exists():
        shutil.rmtree(out)          # dist 是构建产物，data/ 里的东西也是测试垃圾
    out.mkdir(parents=True)

    py_dir = out / "python"
    unpack_embed(zip_path, py_dir)
    pth = rewrite_pth(py_dir)
    say("PATH 文件 : %s -> 含 Lib\\site-packages + import site" % pth.name)

    if args.slim:
        slim_stdlib(py_dir)

    install_deps(py_dir)
    copy_src(out)
    write_launchers(out)

    if not args.no_verify:
        verify(out)
    else:
        say("自检      : 已跳过（--no-verify）")

    clean_runtime(out)
    report_size(out, args.slim)
    if args.zip:
        make_zip(out)

    say("")
    say("完成。分发 %s 整个文件夹，或直接给 zip。" % out.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
