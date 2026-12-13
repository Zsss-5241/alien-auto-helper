# -*- coding: utf-8 -*-
"""基于 ADB 127.0.0.1:5037 协议的纯 Socket 控制客户端。

相比每次操作拉起一次 adb.exe 子进程，本模块除首次拉起守护进程与配对外，
全部指令与内存截图均走本地 TCP 5037 协议，降低延迟并支持中途断线自动重连。
"""

import re
import socket
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from .constants import NO_WINDOW_FLAG, PNG_SIGNATURE, find_adb_binary


class AdbError(RuntimeError):
    """ADB 协议或设备连接异常。"""


def is_wireless_serial(serial: str) -> bool:
    return (":" in serial) or ("_adb-tls-connect" in serial)


def pick_preferred_serial(devices: List[str]) -> str:
    """有线 USB 优先于局域网无线连接。"""
    if not devices:
        return ""
    for dev in devices:
        if not is_wireless_serial(dev):
            return dev
    return devices[0]


class AdbClient:
    """轻量级 ADB SmartSocket 客户端，线程安全地管理本机 adb server 会话。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 5037, adb_bin: Optional[str] = None):
        self.host = host
        self.port = port
        self.adb_bin = adb_bin or find_adb_binary()
        self._lock = threading.Lock()
        self._server_checked = False

    # ------------------------------------------------------------------ server lifecycle
    def ensure_server(self) -> None:
        if self._server_checked:
            try:
                with socket.create_connection((self.host, self.port), timeout=1.5):
                    return
            except OSError:
                self._server_checked = False
        with self._lock:
            try:
                with socket.create_connection((self.host, self.port), timeout=1.5):
                    self._server_checked = True
                    return
            except OSError:
                pass
            try:
                subprocess.run(
                    [self.adb_bin, "start-server"],
                    capture_output=True,
                    timeout=15,
                    creationflags=NO_WINDOW_FLAG,
                )
            except FileNotFoundError as exc:
                raise AdbError(f"找不到 adb.exe（{self.adb_bin}）") from exc
            self._server_checked = True

    def kill_server(self) -> None:
        try:
            with self._connect_raw(timeout=2.0) as sock:
                self._write_pkt(sock, "host:kill")
        except Exception:
            try:
                subprocess.run(
                    [self.adb_bin, "kill-server"],
                    capture_output=True,
                    timeout=5,
                    creationflags=NO_WINDOW_FLAG,
                )
            except Exception:
                pass
        finally:
            self._server_checked = False

    # ------------------------------------------------------------------ low-level protocol
    def _connect_raw(self, timeout: float = 10.0) -> socket.socket:
        return socket.create_connection((self.host, self.port), timeout=timeout)

    @staticmethod
    def _read_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise AdbError("ADB 5037 连接意外关闭")
            buf.extend(chunk)
        return bytes(buf)

    @classmethod
    def _read_status(cls, sock: socket.socket, cmd_desc: str) -> None:
        status = cls._read_exact(sock, 4)
        if status == b"OKAY":
            return
        if status == b"FAIL":
            ln = int(cls._read_exact(sock, 4).decode("ascii"), 16)
            msg = cls._read_exact(sock, ln).decode("utf-8", errors="replace")
            raise AdbError(f"{cmd_desc} 失败: {msg}")
        raise AdbError(f"{cmd_desc} 未知响应: {status!r}")

    @classmethod
    def _write_pkt(cls, sock: socket.socket, text: str) -> None:
        raw = text.encode("utf-8")
        sock.sendall(f"{len(raw):04x}".encode("ascii") + raw)
        cls._read_status(sock, text)

    @classmethod
    def _read_length_payload(cls, sock: socket.socket) -> str:
        ln = int(cls._read_exact(sock, 4).decode("ascii"), 16)
        if ln == 0:
            return ""
        return cls._read_exact(sock, ln).decode("utf-8", errors="replace")

    @staticmethod
    def _drain_stream(sock: socket.socket) -> bytes:
        chunks = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout as exc:
                raise AdbError("ADB 指令读取超时") from exc
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)

    # ------------------------------------------------------------------ host queries
    def list_devices_raw(self) -> List[Tuple[str, str]]:
        self.ensure_server()
        with self._connect_raw(timeout=5.0) as sock:
            self._write_pkt(sock, "host:devices")
            body = self._read_length_payload(sock)
        out = []
        for line in body.splitlines():
            parts = line.split("\t")
            if len(parts) == 2:
                out.append((parts[0].strip(), parts[1].strip()))
        return out

    def list_online_devices(self) -> List[str]:
        return [serial for serial, state in self.list_devices_raw() if state == "device"]

    def connect_wireless(self, addr: str, timeout: float = 10.0) -> Tuple[bool, str]:
        self.ensure_server()
        try:
            with self._connect_raw(timeout=timeout) as sock:
                self._write_pkt(sock, f"host:connect:{addr}")
                msg = self._read_length_payload(sock)
            low = msg.lower()
            return ("connected to" in low or "already connected" in low), msg.strip()
        except Exception as exc:
            return False, str(exc)

    def disconnect_wireless(self, addr: str) -> None:
        try:
            with self._connect_raw(timeout=5.0) as sock:
                self._write_pkt(sock, f"host:disconnect:{addr}")
        except Exception:
            pass

    def _run_cli(self, *args: str, timeout: float = 20.0) -> Tuple[str, int]:
        try:
            p = subprocess.run(
                [self.adb_bin, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=NO_WINDOW_FLAG,
            )
            return ((p.stdout or "") + "\n" + (p.stderr or "")).strip(), p.returncode
        except FileNotFoundError:
            return f"找不到 {self.adb_bin}", 127
        except subprocess.TimeoutExpired:
            return "命令超时", 124

    def mdns_services(self) -> Dict[str, str]:
        """读取 Android 11+ 局域网无线调试广播端口。"""
        self.ensure_server()
        out, _ = self._run_cli("mdns", "services", timeout=10.0)
        found: Dict[str, str] = {}
        for line in out.splitlines():
            low = line.lower()
            parts = line.split()
            if not parts:
                continue
            if "_adb-tls-pairing" in low and "pair" not in found:
                found["pair"] = parts[-1]
            elif "_adb-tls-connect" in low and "connect" not in found:
                found["connect"] = parts[-1]
        return found

    def pair_wireless(self, addr: str, code: str) -> Tuple[bool, str]:
        self.ensure_server()
        out, _ = self._run_cli("pair", addr, str(code).strip(), timeout=30.0)
        low = out.lower()
        ok = ("successfully paired" in low) or ("already paired" in low)
        return ok, out

    # ------------------------------------------------------------------ transport commands
    def shell(self, serial: str, command: str, timeout: float = 15.0) -> str:
        """通过 5037 socket 在设备上执行 shell 命令，不新建 adb.exe 进程。"""
        self.ensure_server()
        try:
            with self._connect_raw(timeout=timeout) as sock:
                self._write_pkt(sock, f"host:transport:{serial}")
                self._write_pkt(sock, f"shell:{command}")
                raw = self._drain_stream(sock)
            return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
        except OSError as exc:
            raise AdbError(f"shell 通信中断: {exc}") from exc

    def exec_raw(self, serial: str, command: str, timeout: float = 20.0) -> bytes:
        """通过 5037 exec 服务直传原始二进制流（无换行符转义，专用于内存截图）。"""
        self.ensure_server()
        try:
            with self._connect_raw(timeout=timeout) as sock:
                self._write_pkt(sock, f"host:transport:{serial}")
                self._write_pkt(sock, f"exec:{command}")
                return self._drain_stream(sock)
        except OSError as exc:
            raise AdbError(f"exec 通信中断: {exc}") from exc

    def screencap_bytes(self, serial: str, timeout: float = 20.0) -> bytes:
        """直接将设备屏幕截图读入内存 PNG bytes，不写临时文件。"""
        data = self.exec_raw(serial, "screencap -p", timeout=timeout)
        idx = data.find(PNG_SIGNATURE)
        if idx < 0:
            raise AdbError("screencap 未返回有效 PNG 数据")
        if idx > 0:
            data = data[idx:]
        if len(data) < 2000:
            raise AdbError("screencap PNG 尺寸异常过小")
        return data

    # ------------------------------------------------------------------ hardware helpers
    def read_hardware_serial(self, serial: str) -> str:
        """读取跨有线/无线保持一致的硬件序列号，回退 android_id。"""
        for cmd in (
            "getprop ro.serialno",
            "getprop ro.boot.serialno",
            "settings get secure android_id",
        ):
            val = self.shell(serial, cmd, timeout=5.0).strip()
            if val and val.lower() not in ("null", "unknown", "none"):
                return val
        return serial.split(":")[0]

    def read_wm_size(self, serial: str) -> Tuple[int, int]:
        """结合当前真实显示方向返回屏幕宽高 (width, height)。"""
        # 优先取 WindowManager 实际旋转后的物理/覆盖分辨率
        out = self.shell(serial, "wm size", timeout=5.0)
        w, h = 0, 0
        m_ov = re.search(r"Override size:\s*(\d+)x(\d+)", out)
        m_ph = re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        match = m_ov or m_ph
        if match:
            w, h = int(match.group(1)), int(match.group(2))
        rot_out = self.shell(serial, "dumpsys window displays", timeout=6.0)
        m_cur = re.search(r"\bcur=(\d+)x(\d+)\b", rot_out)
        if m_cur:
            w, h = int(m_cur.group(1)), int(m_cur.group(2))
        return w, h

    def read_wifi_ip(self, serial: str) -> str:
        """探测设备当前局域网 wlan IP，便于有线连接时记住备用无线地址。"""
        out = self.shell(serial, "ip route", timeout=5.0)
        for line in out.splitlines():
            if "wlan" in line:
                m = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)\b", line)
                if m:
                    return m.group(1)
        return ""

    def read_package_version_code(self, serial: str, pkg: str) -> str:
        """读取目标 App 的 versionCode（快速检测软件是否升级改版）。"""
        out = self.shell(serial, f"dumpsys package {pkg}", timeout=8.0)
        m = re.search(r"versionCode=(\d+)", out)
        if m:
            return m.group(1)
        return ""

    def reconnect_device(
        self,
        current_serial: str,
        known_wifi_ip: str = "",
        known_wifi_port: int = 0,
        timeout: float = 25.0,
        stop_check: Optional[Callable[[], bool]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> str:
        """运行中断线时按有线 USB -> 记忆无线地址 -> mDNS 顺序自愈重连。"""
        deadline = time.time() + timeout
        tried_mdns = False
        while time.time() < deadline:
            if stop_check and stop_check():
                return ""
            try:
                devs = self.list_online_devices()
                if devs:
                    picked = pick_preferred_serial(devs)
                    if self.shell(picked, "echo ok", timeout=4.0) == "ok":
                        return picked
            except Exception:
                pass

            if known_wifi_ip and known_wifi_port:
                addr = f"{known_wifi_ip}:{known_wifi_port}"
                ok, _ = self.connect_wireless(addr, timeout=4.0)
                if ok:
                    try:
                        devs = self.list_online_devices()
                        if devs:
                            return pick_preferred_serial(devs)
                    except Exception:
                        pass

            if not tried_mdns:
                tried_mdns = True
                try:
                    found = self.mdns_services()
                    c_addr = found.get("connect", "")
                    if c_addr:
                        if log:
                            log(f"  [重连] 发现无线调试 {c_addr}，尝试恢复连接…")
                        self.connect_wireless(c_addr, timeout=5.0)
                        devs = self.list_online_devices()
                        if devs:
                            return pick_preferred_serial(devs)
                except Exception:
                    pass
            else:
                tried_mdns = False

            if is_wireless_serial(current_serial):
                try:
                    self._run_cli("reconnect", timeout=4.0)
                except Exception:
                    pass

            time.sleep(2.0)
        return ""
