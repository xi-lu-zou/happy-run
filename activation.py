"""快乐跑步离线激活码（2.4.0 起）。

设计（2026-12-16 定）：
- 激活码是 Ed25519 签名的离线码，软件里只内置公钥，断网也能验；
  私钥只在作者的生成工具/服务器上，伪造不了（普通用户层面）。
- 作者专属码（master）：永久、不限电脑、全功能。
- 给别人的码（user）：带到期时间、绑一台电脑（机器码）。
- 激活状态存在用户数据目录，软件更新不用重新激活。
- 检查更新不设激活门槛（未激活也能更新到新版）。

码格式：HR-XXXXX-...（base32），载荷 20 字节 + 签名 64 字节：
  b"HR1" + 类型(M/U) + 到期时间(uint32, 0=永久) + 机器码哈希(8B) + 随机号(4B)
"""
import base64
import hashlib
import json
import os
import platform
import tempfile
import time
import unicodedata
from pathlib import Path

import ed25519_pure

# 作者签名公钥（私钥不在软件里；换钥匙会让已发的码全部失效，不要换）。
PUBLIC_KEY = bytes.fromhex(
    "a0a7e0c5789fa1e0c471b52555253c70a23f28c3352cab19cd4b53fe6370b5aa")

_PAYLOAD_LEN = 20
_SIG_LEN = 64


def _machine_raw():
    """本机稳定标识：Windows 用 MachineGuid，其它系统用主机名兜底。"""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Microsoft\Cryptography") as key:
                guid, _ = winreg.QueryValueEx(key, "MachineGuid")
            if guid:
                return str(guid)
        except OSError:
            pass
    return platform.node() or "unknown-machine"


def machine_hash():
    return hashlib.sha256(_machine_raw().encode()).digest()[:8]


def machine_code():
    """给作者看的机器码，形如 AB12-CD34-EF56-7890。"""
    hexed = machine_hash().hex().upper()
    return "-".join(hexed[i:i + 4] for i in range(0, 16, 4))


def parse_machine_code(text):
    """机器码文本 -> 8 字节哈希；格式不对返回 None。"""
    text = unicodedata.normalize("NFKC", str(text or ""))
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum()).upper()
    if len(cleaned) != 16:
        return None
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        return None


def decode_code(text):
    """激活码文本 -> (payload, signature)；格式不对返回 None。"""
    # NFKC：全角字母数字（ＨＲ、ＡＢ）也能粘贴激活。
    text = unicodedata.normalize("NFKC", str(text or ""))
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum()).upper()
    if cleaned.startswith("HR"):
        cleaned = cleaned[2:]
    if not cleaned:
        return None
    cleaned += "=" * (-len(cleaned) % 8)
    try:
        raw = base64.b32decode(cleaned)
    except Exception:
        return None
    if len(raw) != _PAYLOAD_LEN + _SIG_LEN:
        return None
    return raw[:_PAYLOAD_LEN], raw[_PAYLOAD_LEN:]


def verify_code(text, now=None):
    """验一个激活码。返回 (ok, info_dict 或错误说明)。

    info: {"kind": "master"|"user", "expires": int(0=永久), "id": hex}
    """
    decoded = decode_code(text)
    if decoded is None:
        return False, "激活码格式不对，请完整复制整串激活码再粘贴。"
    payload, sig = decoded
    if not ed25519_pure.verify(PUBLIC_KEY, payload, sig):
        return False, "激活码无效（签名对不上），请确认没有抄错或漏字。"
    if payload[:3] != b"HR1":
        return False, "这不是快乐跑步的激活码。"
    kind_byte = payload[3:4]
    expires = int.from_bytes(payload[4:8], "big")
    bound = payload[8:16]
    code_id = payload[16:20].hex()
    now = int(time.time() if now is None else now)
    if kind_byte == b"M":
        return True, {"kind": "master", "expires": 0, "id": code_id}
    if kind_byte != b"U":
        return False, "激活码类型不对。"
    if bound != machine_hash():
        return False, "这个激活码绑的是另一台电脑，在这台电脑上用不了。"
    if expires and now > expires:
        return False, "这个激活码已经过期了，请联系作者续期。"
    return True, {"kind": "user", "expires": expires, "id": code_id}


def _activation_path():
    from app_settings import data_dir
    return data_dir() / "activation.json"


def activation_status(now=None):
    """读已保存的激活状态。返回 (ok, info 或 None)。

    每次启动都重新验签 + 查到期/绑机，改文件没用。
    """
    try:
        data = json.loads(_activation_path().read_text(encoding="utf-8"))
        code = str(data.get("code", ""))
    except (OSError, ValueError, AttributeError):
        return False, None
    ok, info = verify_code(code, now=now)
    return (True, info) if ok else (False, None)


def save_activation(code):
    """验过才存。返回 (ok, info 或错误说明)。"""
    ok, info = verify_code(code)
    if not ok:
        return False, info
    path = _activation_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="activation-", suffix=".tmp",
                                         dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"code": str(code).strip(),
                                         "saved_at": int(time.time())}))
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except OSError as error:
        return False, f"激活码是对的，但保存失败：{error}"
    return True, info


def status_text(info):
    if not info:
        return "未激活"
    if info.get("kind") == "master":
        return "已激活 · 作者专属（永久）"
    expires = int(info.get("expires") or 0)
    if not expires:
        return "已激活 · 永久"
    return "已激活 · 到期 " + time.strftime("%Y-%m-%d", time.localtime(expires))
