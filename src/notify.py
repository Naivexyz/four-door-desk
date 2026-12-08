"""可选的 Windows 通知。任何失败都吞掉，不影响主流程。"""

from __future__ import annotations

import subprocess
import sys

# powershell.exe 是控制台子系统程序；仅加 -WindowStyle Hidden 仍会闪出黑窗口。
# CREATE_NO_WINDOW (0x08000000) 禁止为子进程分配控制台，通知本身不受影响。
CREATE_NO_WINDOW = 0x08000000


def _hidden_popen_kwargs() -> dict:
    """Windows 下无窗口启动子进程：CREATE_NO_WINDOW + STARTF_USESHOWWINDOW/SW_HIDE。"""
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0  # SW_HIDE
    return {
        "startupinfo": startupinfo,
        "creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW)),
    }


def send_windows_toast(title: str, body: str) -> bool:
    """用 PowerShell + Windows Runtime 发一条通知。失败返回 False。"""
    if sys.platform != "win32":
        return False
    # 转义单引号，避免把用户数据拼进脚本时出错
    def _xml(s: str, n: int) -> str:
        s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return s.replace("'", "''")[:n]

    title_s = _xml(title, 80)
    body_s = _xml(body, 200)
    script = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$template = @"
<toast>
  <visual>
    <binding template="ToastGeneric">
      <text>{title_s}</text>
      <text>{body_s}</text>
    </binding>
  </visual>
</toast>
"@
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($template)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("ChannelSignal").Show($toast)
"""
    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-Command",
                script,
            ],
            check=False,
            capture_output=True,
            timeout=8,
            **_hidden_popen_kwargs(),
        )
        return True
    except Exception:
        return False
