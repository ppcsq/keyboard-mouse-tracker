# -*- coding: utf-8 -*-
"""把 keyboard-mouse-tracker 打包成 Windows 免安装目录。

不用 PyInstaller：它的自解压引导代码被大量恶意样本复用，杀软按特征命中。
这里把官方嵌入式 Python 摊在目录里，由 pythonw.exe 直接执行 .py。

用哪个解释器跑，就按哪个版本打包（wheel 的 ABI tag 由跑 pip 的解释器决定）。

    python pack/build.py [--zip] [--slim] [--offline] [--source]

产物：
    dist/keyboard-mouse-tracker/
        python/             嵌入式解释器 + Lib/site-packages
        app/src/            源码编译成的 .pyc（--source 则保留明文 .py）
        keyboard-mouse-tracker.cmd    唯一入口
        README.txt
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
DEFAULT_OUT = ROOT / "dist" / "keyboard-mouse-tracker"

# 嵌入式包只发布到 python.org，没有国内镜像
EMBED_URL = "https://www.python.org/ftp/python/{v}/python-{v}-embed-amd64.zip"

# 不能删 email / socket：logging.handlers 会 import smtplib，smtplib 又要这两样
SLIM_PACKAGES = {
    "test", "idlelib", "tkinter", "lib2to3", "distutils", "ensurepip",
    "pydoc_data", "msilib", "curses", "turtledemo", "__phello__",
}

def say(msg=""):
    print(msg, flush=True)


def fail(msg):
    say("失败：" + msg)
    raise SystemExit(1)


# --------------------------------------------------------------------------
# 1. 工具链检查
# --------------------------------------------------------------------------
def host_version():
    """构建机 = 目标机：wheel 的 ABI tag 由跑 pip 的解释器决定。"""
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
    """_pth 必须加 site-packages 并 import site，否则 pip 装什么都 import 不到。"""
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
    """重打包标准库 zip。默认不做，省不到 1MB 却要担间接 import 的风险。"""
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


# --------------------------------------------------------------------------
# 4. 放源码 + 启动器
# --------------------------------------------------------------------------
def copy_src(out):
    """必须保留 src/ 这层：main.py 用 ROOT = dirname(HERE) 推数据目录。"""
    src_dst = out / "app" / "src"

    def ignore(dirpath, names):
        """tests 不进分发包。"""
        return {n for n in names
                if n in ("__pycache__", "tests")
                or n.endswith((".pyc", ".pyo"))}

    shutil.copytree(ROOT / "src", src_dst, ignore=ignore)
    return src_dst


# 用目标解释器跑：marshal 格式不跨版本，构建机的 Python 读不了别的版本的 pyc
_MANGLE = r'''
import marshal, sys, types
from pathlib import Path

def mangle(code):
    # 参数、cell/free 变量不能改：调用方用关键字参数、闭包按名字绑定。
    # 只改函数体里的局部临时变量，它们不会被任何字符串引用。
    keep = set(code.co_varnames[:code.co_argcount + code.co_kwonlyargcount])
    keep |= set(code.co_cellvars) | set(code.co_freevars)
    n = [0]
    def new_name():
        n[0] += 1
        return "v%d" % n[0]
    varnames = tuple(name if name in keep else new_name()
                     for name in code.co_varnames)
    consts = tuple(mangle(c) if isinstance(c, types.CodeType) else c
                   for c in code.co_consts)
    return code.replace(co_filename="<hidden>", co_varnames=varnames,
                        co_consts=consts)

root = Path(sys.argv[1])
count = 0
for path in root.rglob("*.pyc"):
    data = path.read_bytes()
    header, body = data[:16], data[16:]
    path.write_bytes(header + marshal.dumps(mangle(marshal.loads(body))))
    count += 1
print(count)
'''


def build_pyc(py_dir, src_dst):
    """编译成 .pyc 并删掉 .py，再改写字节码：去 docstring / 去源码路径 / 局部变量改名。

    -b 让 .pyc 落在源码同目录；默认的 __pycache__ 布局在没有 .py 时无法 import。
    -OO 去掉 docstring 与 assert，pyc 里的说明文字随之消失。
    改写只碰局部变量名和 co_filename：属性名、方法名、字典键、模块路径大量以
    字符串形式被引用，一动就炸。行号保留，否则 crash.txt 失去定位价值。
    pyc 不是加密，只是门槛：能挡住记事本，挡不住专门逆向的人。
    """
    done = subprocess.run([str(py_dir / "python.exe"), "-OO", "-m", "compileall",
                           "-b", "-q", str(src_dst)],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if done.returncode != 0:
        say((done.stdout or "") + (done.stderr or ""))
        fail("compileall 失败")
    for path in src_dst.rglob("*.py"):
        path.unlink()
    for path in src_dst.rglob("__pycache__"):
        shutil.rmtree(path, ignore_errors=True)

    script = py_dir / "_mangle.py"
    script.write_text(_MANGLE, encoding="utf-8")
    try:
        done = subprocess.run([str(py_dir / "python.exe"), str(script), str(src_dst)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    finally:
        script.unlink(missing_ok=True)
    if done.returncode != 0:
        say((done.stdout or "") + (done.stderr or ""))
        fail("字节码改写失败")
    say("源码      : 编译成 %d 个 .pyc（去 docstring/路径，局部变量改名）"
        % int((done.stdout or "0").strip()))


LAUNCHER = """@echo off
rem keyboard-mouse-tracker: launch the tray and return. No console stays open.
setlocal
pushd "%~dp0"
start "" "python\\pythonw.exe" "app\\src\\__ENTRY__"
popd
endlocal
"""

README = """keyboard-mouse-tracker - 键鼠行为统计（Windows 免安装）
================================================

启动
    双击 keyboard-mouse-tracker.cmd。托盘区出现图标即开始统计。
    程序只累计次数，不记录任何按键内容、窗口标题、屏幕画面。
    没有命令行参数，所有操作都在托盘右键菜单里。

托盘菜单
    查看图表      用默认浏览器打开当天图表（每次覆盖同一份 report.html）
                  图表是打开瞬间的快照；刷新页面不更新，要重新点这一项
    打开数据目录  app\\data 下的 CSV，一天一行
    诊断信息      生成 app\\diagnostics.txt 并打开。
                  报表显示"未采集"或数字不对时，先看这个文件
    时段统计    默认开启，按 15 分钟切时段；关掉就不记录
    开机自启      默认开启，登录 Windows 自动运行；可随时取消
    暂停记录      停下采集，图标加一道斜杠
    退出          彻底退出

卸载
    直接删掉整个文件夹即可。开机自启的脚本发现程序不在，会自动清除自己。

目录说明
    app\\data\\         采集结果
    app\\reports\\      图表 HTML
    app\\diagnostics.txt 最近一次诊断结果
    app\\crash.txt      崩溃记录，正常运行时为空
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


def write_launchers(out, entry="main.pyc"):
    # .cmd 用 ASCII + CRLF：中文注释在 GBK 控制台下会变乱码甚至截断命令
    write_text(out / "keyboard-mouse-tracker.cmd", LAUNCHER.replace("__ENTRY__", entry), "ascii")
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
    src = out / "app" / "src"
    root = out / "app"

    say("自检 1/2  : 导入")
    code = (
        "import sys, os;"
        "sys.path.insert(0, os.path.abspath(r'{src}'));"
        "import core, platform_win, report;"
        "from ui import tray;"
        "import PIL, pystray;"
        "print('OK tray=%s pillow=%s pystray=%s' % "
        "(tray.available(), PIL.__version__, pystray.__name__))"
    ).format(src=str(src))
    done = _run([str(py), "-c", code])
    if done.returncode != 0 or "OK" not in done.stdout:
        say((done.stdout or "") + (done.stderr or ""))
        fail("打包后的解释器 import 失败（见上）")
    say("            " + done.stdout.strip())

    # 装配一遍并取诊断文本，等价于用户点托盘「诊断信息」
    say("自检 2/2  : 装配模块 + 诊断")
    code = (
        "import sys, os, logging\n"
        "sys.path.insert(0, r'{src}')\n"
        "import main\n"
        "from core import Config\n"
        "cfg = Config.load(os.path.join(r'{root}', 'config.json'))\n"
        "app = main.App(cfg, logging.getLogger('verify')).build()\n"
        "print('\\n'.join(app.diagnostics()))\n"
    ).format(src=str(src), root=str(root))
    done = _run([str(py), "-c", code])
    if done.returncode != 0:
        say((done.stdout or "") + (done.stderr or ""))
        fail("装配自检退出码 %d" % done.returncode)
    body = (done.stdout or "").strip()
    for must in ("屏幕", "已装配", "mouse", "keyboard"):
        if must not in body:
            say(body)
            fail("诊断输出里没有 %r，模块没装配上" % must)
    for line in body.splitlines():
        if any(k in line for k in ("屏幕", "换算", "已装配", "Raw Input", "今日")):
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
    """自检会建出 data/ 和 crash.txt，分发物要停在"还没人用过"的状态。"""
    removed = []
    for rel in ("app/data", "app/logs", "app/reports"):
        path = out / rel
        if path.exists():
            shutil.rmtree(path)
            removed.append(rel)
    for rel in ("app/config.json", "app/crash.txt"):
        path = out / rel
        if path.exists():
            path.unlink()
            removed.append(rel)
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
    parser = argparse.ArgumentParser(description="打包 keyboard-mouse-tracker 为免安装目录")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录")
    parser.add_argument("--offline", action="store_true", help="只用缓存里的解释器包")
    parser.add_argument("--slim", action="store_true", help="裁剪标准库（有风险）")
    parser.add_argument("--zip", action="store_true", help="额外打出 zip")
    parser.add_argument("--no-verify", action="store_true", help="跳过启动自检")
    parser.add_argument("--source", action="store_true",
                        help="保留明文 .py 源码（默认只发 .pyc）")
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
    src_dst = copy_src(out)
    if args.source:
        say("源码      : 保留明文 .py")
        entry = "main.py"
    else:
        build_pyc(py_dir, src_dst)
        entry = "main.pyc"
    write_launchers(out, entry)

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
