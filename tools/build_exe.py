# -*- coding: utf-8 -*-
"""使用当前环境下的 PyInstaller 一键打包成独立纯 EXE 发布目录与 ZIP 包。

构建策略（幂等、非破坏性）：
1. 每次打包都在系统临时目录里完成 Analysis / COLLECT，不删除 ``build``、``dist`` 下
   已有内容，避免任何递归删除动作；
2. 打包完成后把产物逐个文件覆盖同步到 ``dist/<应用名>/``，并清理上一版残留但新版
   已不存在的单文件（只删文件，不删目录树）；
3. 对同步后的 EXE 跑一次 ``--selftest``，通过后再生成 ``release/*.zip``。
"""

import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

APP_NAME = "外星仔全自动助手"


def _collect_files(root_dir: str) -> set:
    found = set()
    for base, _dirs, files in os.walk(root_dir):
        for fn in files:
            found.add(os.path.relpath(os.path.join(base, fn), root_dir))
    return found


def _is_internal(rel_path: str) -> bool:
    """隐藏目录/文件（如 .workbuddy、.gitkeep）属于本地工作数据，不进产物也不参与清理。"""
    return any(part.startswith(".") for part in rel_path.replace("\\", "/").split("/"))


def _sync_tree(src: str, dst: str) -> int:
    """把 src 逐文件同步到 dst：覆盖更新，并删除 dst 中已不存在的残留文件。"""
    os.makedirs(dst, exist_ok=True)
    before = {rel for rel in _collect_files(dst) if not _is_internal(rel)}
    after_src = _collect_files(src)

    for rel in sorted(after_src):
        target = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(os.path.join(src, rel), target)

    removed = 0
    for rel in sorted(before - after_src):
        stale = os.path.join(dst, rel)
        try:
            os.remove(stale)
            removed += 1
        except OSError:
            pass
    return removed


def main() -> int:
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    entry = os.path.join(root, "src", "run_web.py")
    webui_src = os.path.join(root, "src", "alien_helper", "webui")
    icon = os.path.join(root, "assets", "app.ico")
    adb_dir = os.path.join(root, "runtime", "adb")
    assets_dir = os.path.join(root, "assets")
    dist_dir = os.path.join(root, "dist")
    release_dir = os.path.join(root, "release")
    bundle = os.path.join(dist_dir, APP_NAME)
    exe_path = os.path.join(bundle, f"{APP_NAME}.exe")

    if not os.path.isfile(os.path.join(adb_dir, "adb.exe")):
        raise FileNotFoundError(f"缺少 adb.exe：{adb_dir}")

    staging_root = tempfile.mkdtemp(prefix="alien_helper_build_")
    spec_out = os.path.join(staging_root, "staging")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        APP_NAME,
        "--icon",
        icon,
        "--paths",
        os.path.join(root, "src"),
        "--add-data",
        f"{assets_dir};assets",
        "--add-data",
        f"{webui_src};alien_helper/webui",
        "--add-binary",
        f"{os.path.join(adb_dir, 'adb.exe')};adb",
        "--add-binary",
        f"{os.path.join(adb_dir, 'AdbWinApi.dll')};adb",
        "--add-binary",
        f"{os.path.join(adb_dir, 'AdbWinUsbApi.dll')};adb",
        "--collect-all",
        "winrt",
        "--collect-submodules",
        "pystray",
        "--hidden-import",
        "typing_extensions",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "_tkinter",
        "--distpath",
        os.path.join(spec_out, "dist"),
        "--workpath",
        os.path.join(spec_out, "work"),
        "--specpath",
        spec_out,
        entry,
    ]
    print("Running PyInstaller...")
    p = subprocess.run(cmd, cwd=root)
    if p.returncode != 0:
        print(f"PyInstaller failed with {p.returncode}; staging kept at {spec_out}")
        return p.returncode

    fresh_bundle = os.path.join(spec_out, "dist", APP_NAME)
    if not os.path.isdir(fresh_bundle):
        print(f"未找到打包产物：{fresh_bundle}")
        return 1

    removed = _sync_tree(fresh_bundle, bundle)
    print(f"已同步产物到 {bundle}（清理旧文件 {removed} 个）")

    usage_src = os.path.join(root, "USAGE.md")
    if os.path.isfile(usage_src):
        shutil.copyfile(usage_src, os.path.join(bundle, "使用说明.md"))
    changelog_src = os.path.join(root, "CHANGELOG.md")
    if os.path.isfile(changelog_src):
        shutil.copyfile(changelog_src, os.path.join(bundle, "更新日志.md"))

    print("Running packaged --check & --selftest...")
    try:
        chk = subprocess.run(
            [exe_path, "--check"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90,
        )
        print(chk.stdout)
        st = subprocess.run(
            [exe_path, "--selftest"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90,
        )
        print(st.stdout)
        ok = (
            chk.returncode == 0
            and "WEB_CHECK_OK" in (chk.stdout or "")
            and st.returncode == 0
            and "SELFTEST_OK" in (st.stdout or "")
        )
        if not ok:
            print(chk.stderr)
            print(st.stderr)
    except subprocess.TimeoutExpired:
        print("--check / --selftest 超时（90s）")
        ok = False
    if not ok:
        print("打包校验失败：未通过 --check 或 --selftest")
        return 1

    os.makedirs(release_dir, exist_ok=True)
    zip_path = os.path.join(release_dir, "waixingzai-auto-helper-v2.0.0-win64.zip")
    if os.path.exists(zip_path):
        os.remove(zip_path)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for base, _dirs, files in os.walk(bundle):
            for fn in files:
                full = os.path.join(base, fn)
                rel = os.path.relpath(full, bundle)
                if _is_internal(rel):
                    continue
                zf.write(full, rel)
    print(f"Package created: {zip_path}")

    # 临时目录尽力清理，失败也不影响产物
    try:
        shutil.rmtree(spec_out, ignore_errors=True)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
