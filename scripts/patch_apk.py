"""
自动修补并重签名 FFBE 离线版 APK（纯离线模式 + 全盘更新目录重定向）。

主要修补内容：
1. AndroidManifest.xml：注入 MANAGE_EXTERNAL_STORAGE 权限，并在 DataDownloadActivity 启动时申请授权。
2. DataUpdates：全部更新读写重定向到 /sdcard/Download/updates，保留本地 latest.json 与 .zip 分包不被自动删除，
   禁用在线联网检查与 GitHub 回退校验，并在 prepareStartup 中检测到底包更新后立即安装。
3. 使用固定签名密钥库（默认 scripts/ffbe_zh.keystore，支持 FFBE_KS_PASS 环境变量）重打包签名。
"""
import argparse
import json
import os
import struct
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

SCRIPTS_DIR     = Path(__file__).resolve().parent
ROOT_DIR        = SCRIPTS_DIR.parent
TOOLS_DIR       = SCRIPTS_DIR / "tools"
DEFAULT_KEYSTORE = SCRIPTS_DIR / "ffbe_zh.keystore"
DEFAULT_KS_ALIAS = "ffbe_zh"
# 密码优先从环境变量读取，未设置则回退到默认值（向后兼容）
DEFAULT_KS_PASS  = os.environ.get("FFBE_KS_PASS", "ffbe_zh_123456")

CHECK_ALL_FILES_METHOD = """
.method private static checkAllFilesPermission(Landroid/app/Activity;)Z
    .registers 4

    sget v0, Landroid/os/Build$VERSION;->SDK_INT:I

    const/16 v1, 0x1e

    if-lt v0, v1, :cond_35

    invoke-static {}, Landroid/os/Environment;->isExternalStorageManager()Z

    move-result v0

    if-nez v0, :cond_35

    new-instance v0, Landroid/content/Intent;

    const-string v1, "android.settings.MANAGE_APP_ALL_FILES_ACCESS_PERMISSION"

    invoke-direct {v0, v1}, Landroid/content/Intent;-><init>(Ljava/lang/String;)V

    new-instance v1, Ljava/lang/StringBuilder;

    invoke-direct {v1}, Ljava/lang/StringBuilder;-><init>()V

    const-string v2, "package:"

    invoke-virtual {v1, v2}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    move-result-object v1

    invoke-virtual {p0}, Landroid/app/Activity;->getPackageName()Ljava/lang/String;

    move-result-object v2

    invoke-virtual {v1, v2}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    move-result-object v1

    invoke-virtual {v1}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;

    move-result-object v1

    invoke-static {v1}, Landroid/net/Uri;->parse(Ljava/lang/String;)Landroid/net/Uri;

    move-result-object v1

    invoke-virtual {v0, v1}, Landroid/content/Intent;->setData(Landroid/net/Uri;)Landroid/content/Intent;

    invoke-virtual {p0, v0}, Landroid/app/Activity;->startActivity(Landroid/content/Intent;)V

    invoke-virtual {p0}, Landroid/app/Activity;->finish()V

    const/4 v0, 0x0

    return v0

    :cond_35
    const/4 v0, 0x1

    return v0
.end method
""".strip("\n")


def run_cmd(cmd: list[str], desc: str) -> None:
    """
    执行外部命令；失败时打印完整 stderr 后抛出异常。
    以字节模式捕获输出，再以系统本地编码（fallback: UTF-8 replace）解码，
    避免 uber-apk-signer 等 Java 工具在中文 Windows 下输出 GBK 字节导致 UnicodeDecodeError。
    """
    import locale
    print(f"[执行] {desc}: {' '.join(cmd)}")
    proc = subprocess.run(cmd, capture_output=True)
    enc = locale.getpreferredencoding(False) or "utf-8"
    stdout = proc.stdout.decode(enc, errors="replace") if proc.stdout else ""
    stderr = proc.stderr.decode(enc, errors="replace") if proc.stderr else ""
    if stdout:
        print(stdout, end="")
    if proc.returncode != 0:
        if stderr:
            print(f"[stderr]\n{stderr}", end="")
        raise RuntimeError(f"{desc} 失败（退出码 {proc.returncode}）")


def find_tool(explicit: str, candidates: list[str]) -> str | None:
    """按显式参数 -> scripts/tools -> 系统 PATH 顺序查找外部工具（apktool / signer / zipalign）。"""
    if explicit:
        p = Path(explicit)
        if p.exists():
            return str(p)
        found = shutil.which(explicit)
        if found:
            return found
        raise FileNotFoundError(f"指定的工具不存在: {explicit}")

    for name in candidates:
        local = TOOLS_DIR / name
        if local.exists():
            return str(local)
        found = shutil.which(name)
        if found:
            return found
    return None


def find_latest_apk(apk_dir: Path) -> Path:
    """返回指定目录下按修改时间排序的最新 .apk 文件。"""
    apks = sorted(apk_dir.glob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not apks:
        raise FileNotFoundError(f"在 {apk_dir} 中找不到任何 .apk 文件")
    return apks[0]


def ensure_keystore(keystore: Path, alias: str, password: str) -> Path:
    """若固定签名密钥库不存在，则调用 keytool 自动生成 100 年有效期 RSA 密钥库。"""
    if keystore.exists():
        return keystore
    keytool = shutil.which("keytool")
    if not keytool:
        raise RuntimeError(f"未找到 keytool，无法生成签名密钥库: {keystore}")
    keystore.parent.mkdir(parents=True, exist_ok=True)
    print(f"[密钥] 首次使用，正在生成固定签名密钥库（请妥善保存，以后覆盖安装需用同一把密钥）: {keystore}")
    run_cmd(
        [
            keytool,
            "-genkeypair", "-v",
            "-keystore",   str(keystore),
            "-alias",      alias,
            "-keyalg",     "RSA",
            "-keysize",    "2048",
            "-validity",   "36500",
            "-storepass",  password,
            "-keypass",    password,
            "-dname",      "CN=FFBE_localization, OU=Offline, O=FFBE_localization, L=Local, ST=Local, C=CN",
        ],
        "生成固定签名密钥库",
    )
    return keystore


def find_smali_file(decompiled_dir: Path, rel_path: str) -> Path:
    """遍历 apktool 解包后的 smali* 目录定位目标类的 Smali 文件。"""
    for smali_root in sorted(decompiled_dir.glob("smali*")):
        if not smali_root.is_dir():
            continue
        candidate = smali_root / rel_path
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"在 {decompiled_dir}\\smali* 中找不到 {rel_path}")


def patch_manifest(manifest_path: Path) -> bool:
    """向 AndroidManifest.xml 注入 MANAGE_EXTERNAL_STORAGE 权限（Android 11+ 本地更新目录读写必需）。"""
    text = manifest_path.read_text(encoding="utf-8")
    perm = '<uses-permission android:name="android.permission.MANAGE_EXTERNAL_STORAGE" />'
    if "android.permission.MANAGE_EXTERNAL_STORAGE" in text:
        print("[跳过] AndroidManifest.xml 已包含 MANAGE_EXTERNAL_STORAGE 权限")
        return False

    m = re.search(r"^([ \t]*)<application\b", text, flags=re.MULTILINE)
    if not m:
        raise RuntimeError("AndroidManifest.xml 中找不到 <application 节点")
    indent  = m.group(1)
    patched = text[: m.start()] + f"{indent}{perm}\n{indent}" + text[m.start() + len(indent) :]
    manifest_path.write_text(patched, encoding="utf-8")
    print("[完成] AndroidManifest.xml 已添加 MANAGE_EXTERNAL_STORAGE 权限")
    return True


def replace_method(text: str, method_name: str, replacer) -> str:
    """在 Smali 类文本中精确定位唯一同名方法并应用替换回调。"""
    pat = re.compile(
        rf"(^\.method\b[^\n]*\b{re.escape(method_name)}\([^\n]*\n.*?^\.end method)",
        flags=re.MULTILINE | re.DOTALL,
    )
    matches = list(pat.finditer(text))
    if not matches:
        raise RuntimeError(f"找不到方法: {method_name}")
    if len(matches) > 1:
        raise RuntimeError(f"找到多个同名方法 {method_name}，请手动确认")
    m       = matches[0]
    new_block = replacer(m.group(1))
    return text[: m.start()] + new_block + text[m.end() :]


def ensure_min_locals(body: str, min_locals: int, label: str) -> str:
    """确保方法的 .locals 至少为 min_locals（或等效的 .registers），避免局部变量覆盖 p0(this)。"""
    locals_m = re.search(r'^([ \t]*\.locals\s+)(\d+)\b', body, flags=re.MULTILINE)
    if locals_m:
        cur = int(locals_m.group(2))
        if cur < min_locals:
            print(f"[修正] {label} .locals {cur} -> {min_locals}")
            return body[: locals_m.start()] + f"{locals_m.group(1)}{min_locals}" + body[locals_m.end() :]
        return body
    regs_m = re.search(r'^([ \t]*\.registers\s+)(\d+)\b', body, flags=re.MULTILINE)
    if regs_m:
        cur = int(regs_m.group(2))
        # 保守按至少保留 2 个参数位估计；仅当明显不足时提示并提升
        min_regs = min_locals + 2
        if cur < min_regs:
            print(f"[修正] {label} .registers {cur} -> {min_regs}")
            return body[: regs_m.start()] + f"{regs_m.group(1)}{min_regs}" + body[regs_m.end() :]
    return body


def _patch_redirect_updates(method_text: str, method_label: str) -> str:
    """将 Context.getExternalFilesDir("updates") 重定向到共享目录 /sdcard/Download/updates。"""
    if '"/sdcard/Download/updates"' in method_text:
        print(f"[跳过] {method_label} 已重定向到 /sdcard/Download/updates")
        return method_text

    pat = re.compile(
        r'([ \t]*)const-string ([vp]\d+), "updates"\s+'
        r'invoke-virtual \{([vp]\d+), \2\}, Landroid/content/Context;->getExternalFilesDir\(Ljava/lang/String;\)Ljava/io/File;\s+'
        r'move-result-object ([vp]\d+)'
    )
    m = pat.search(method_text)
    if not m:
        raise RuntimeError(f"{method_label} 中未匹配到 getExternalFilesDir(\"updates\") 代码块")

    indent, str_reg, _ctx_reg, res_reg = m.group(1), m.group(2), m.group(3), m.group(4)
    updated = method_text
    if res_reg == str_reg:
        str_reg = "v1" if res_reg == "v0" else "v0"
        need    = 2 if str_reg == "v1" else 1
        updated = ensure_min_locals(updated, need, method_label)
        m       = pat.search(updated)

    replacement = (
        f"{indent}new-instance {res_reg}, Ljava/io/File;\n\n"
        f'{indent}const-string {str_reg}, "/sdcard/Download/updates"\n\n'
        f"{indent}invoke-direct {{{res_reg}, {str_reg}}}, Ljava/io/File;-><init>(Ljava/lang/String;)V"
    )
    print(f"[完成] {method_label} 已重定向为 /sdcard/Download/updates ({res_reg}, {str_reg})")
    return updated[: m.start()] + replacement + updated[m.end() :]



def _patch_validate_remove_github_url(body: str) -> str:
    """移除 DataUpdates.validate() 中硬编码的 GitHub URL 前缀校验。"""
    if "https://github.com/Elvlin/" not in body:
        print("[跳过] DataUpdates.validate 已移除 GitHub URL 前缀校验")
        return body

    # 匹配两种 Smali 编译写法：
    # 1) beta/新版：先读入寄存器 v6，再 invoke getString("url") + startsWith(v6) + if-eqz
    # 2) 旧版：在 getString("url") 和 startsWith 之间内联 const-string
    pat_v6 = re.compile(
        r'[ \t]*invoke-virtual \{([vp]\d+), ([vp]\d+)\}, Lorg/json/JSONObject;->getString\(Ljava/lang/String;\)Ljava/lang/String;\s+'
        r'move-result-object ([vp]\d+)\s+'
        r'invoke-virtual \{\3, ([vp]\d+)\}, Ljava/lang/String;->startsWith\(Ljava/lang/String;\)Z\s+'
        r'move-result \3\s+'
        r'if-eqz \3, :cond_\w+[ \t]*\n?'
    )
    pat_inline = re.compile(
        r'[ \t]*invoke-virtual \{([vp]\d+), ([vp]\d+)\}, Lorg/json/JSONObject;->getString\(Ljava/lang/String;\)Ljava/lang/String;\s+'
        r'move-result-object ([vp]\d+)\s+'
        r'const-string ([vp]\d+), "https://github\.com/Elvlin/[^"]+/releases/download/"\s+'
        r'invoke-virtual \{\3, \4\}, Ljava/lang/String;->startsWith\(Ljava/lang/String;\)Z\s+'
        r'move-result \3\s+'
        r'if-eqz \3, :cond_\w+[ \t]*\n?'
    )

    body_new, n1 = pat_v6.subn("", body)
    body_new, n2 = pat_inline.subn("", body_new)
    total = n1 + n2
    if total == 0:
        raise RuntimeError("DataUpdates.validate 中未匹配到 GitHub URL 前缀校验代码块")

    # 顺带清理残留的 GitHub URL 常量行，避免误以为仍在使用
    body_new = re.sub(
        r'[ \t]*const-string [vp]\d+, "https://github\.com/Elvlin/[^"]+/releases/download/"[ \t]*\n',
        "",
        body_new,
    )
    print(f"[完成] DataUpdates.validate 已移除 {total} 处 GitHub URL 硬编码校验")
    return body_new


def _patch_fetch_latest_offline_only(body: str) -> str:
    """移除 DataUpdates.fetchLatest() 中的在线 GitHub 拉取分支，仅保留本地读取。"""
    if "raw.githubusercontent.com" not in body:
        print("[跳过] DataUpdates.fetchLatest 已禁用在线拉取")
        return body

    # 定位到本地读取返回之后（return-object v0）的在线拉取入口
    pat_tail = re.compile(
        r'(^[ \t]*if-eqz (v\d+), (:cond_\w+)\s+'
        r'return-object \2\s+)'
        r'(?:\.line \d+\s+)?'
        r'\3\b.*\Z',
        flags=re.MULTILINE | re.DOTALL,
    )
    m = pat_tail.search(body)
    if not m:
        raise RuntimeError("DataUpdates.fetchLatest 中未匹配到在线回退代码块")

    is_two_arg = "(Landroid/content/Context;Z)" in body.splitlines()[0]
    label = m.group(3)
    if is_two_arg:
        offline_tail = (
            f"{label}\n"
            f"    if-eqz p1, :cond_offline_err\n\n"
            f"    return-object v1\n\n"
            f"    :cond_offline_err\n"
            f"    new-instance v0, Ljava/io/IOException;\n\n"
            f'    const-string v2, "Offline mode: /sdcard/Download/updates/latest.json is missing or invalid."\n\n'
            f"    invoke-direct {{v0, v2}}, Ljava/io/IOException;-><init>(Ljava/lang/String;)V\n\n"
            f"    throw v0\n"
            f".end method"
        )
    else:
        offline_tail = (
            f"{label}\n"
            f"    new-instance v0, Ljava/io/IOException;\n\n"
            f'    const-string v2, "Offline mode: /sdcard/Download/updates/latest.json is missing or invalid."\n\n'
            f"    invoke-direct {{v0, v2}}, Ljava/io/IOException;-><init>(Ljava/lang/String;)V\n\n"
            f"    throw v0\n"
            f".end method"
        )

    print("[完成] DataUpdates.fetchLatest 已移除 GitHub 在线拉取，仅保留本地 latest.json 读取")
    return body[: m.start()] + m.group(1) + offline_tail


def _patch_method_return_false(body: str, label: str) -> str:
    """将返回 Z 的方法体替换为恒返回 false（用于强制禁用联网状态检测）。"""
    header = body.splitlines()[0]
    if "const/4 v0, 0x0\n\n    return v0" in body:
        print(f"[跳过] {label} 已设为恒返回 false")
        return body
    print(f"[完成] {label} 已禁用（恒返回 false）")
    return (
        f"{header}\n"
        f"    .locals 1\n\n"
        f"    const/4 v0, 0x0\n\n"
        f"    return v0\n"
        f".end method"
    )


def _patch_method_throw_offline(body: str, label: str, msg: str) -> str:
    """将在线下载方法体替换为立即抛出本地离线提示异常。"""
    header = body.splitlines()[0]
    if msg in body:
        print(f"[跳过] {label} 已禁用在线下载")
        return body
    print(f"[完成] {label} 已禁用在线下载")
    return (
        f"{header}\n"
        f"    .locals 2\n"
        f"    .annotation system Ldalvik/annotation/Throws;\n"
        f"        value = {{\n"
        f"            Ljava/lang/Exception;\n"
        f"        }}\n"
        f"    .end annotation\n\n"
        f"    new-instance v0, Ljava/io/IOException;\n\n"
        f'    const-string v1, "{msg}"\n\n'
        f"    invoke-direct {{v0, v1}}, Ljava/io/IOException;-><init>(Ljava/lang/String;)V\n\n"
        f"    throw v0\n"
        f".end method"
    )


def _patch_prepare_startup_immediate_local(body: str) -> str:
    """
    在 prepareStartup 中，当 discoverUpdate 检测到本地 latest.json 有新 revision 并写出 available.json 后，
    立即跳转到安装流程（不再拖延到下一次重启才更新）。
    """
    if ":cond_local_apply" in body:
        print("[跳过] DataUpdates.prepareStartup 已启用同次启动自动更新")
        return body

    pat = re.compile(
        r'([ \t]*:cond_4\s+'
        r'if-nez p1, :cond_6\s+'
        r'invoke-static \{p0\}, Lcom/exvius/local/DataUpdates;->ready\(Landroid/content/Context;\)Z\s+'
        r'move-result (v\d+)\s+'
        r'if-eqz \2, :cond_6\s+'
        r'(?:\.line \d+\s+)?)'
        r'sget-boolean p1, Lcom/exvius/local/DataUpdates;->updateDiscoveredThisProcess:Z\s+'
        r'if-nez p1, :cond_5\s+'
        r'invoke-static \{p0, (v\d+), (v\d+)\}, Lcom/exvius/local/DataUpdates;->discoverUpdate\(Landroid/content/Context;Ljava/io/File;I\)V\s+'
        r'(?:\.line \d+\s+)?'
        r':cond_5\s+'
        r'return (v\d+)',
    )
    m = pat.search(body)
    if not m:
        print("[跳过] DataUpdates.prepareStartup 未匹配到延迟更新分支（保持默认行为）")
        return body

    prefix, tmp_reg, avail_reg, appver_reg, ret_reg = (
        m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
    )
    # 注意保持 p1 = 0 不被覆盖，后续 :goto_0 的 installData 需要 p1 == 0
    replacement = (
        f"{prefix}"
        f"sget-boolean {tmp_reg}, Lcom/exvius/local/DataUpdates;->updateDiscoveredThisProcess:Z\n\n"
        f"    if-nez {tmp_reg}, :cond_5\n\n"
        f"    invoke-static {{p0, {avail_reg}, {appver_reg}}}, Lcom/exvius/local/DataUpdates;->discoverUpdate(Landroid/content/Context;Ljava/io/File;I)V\n\n"
        f"    invoke-virtual {{{avail_reg}}}, Ljava/io/File;->isFile()Z\n\n"
        f"    move-result {tmp_reg}\n\n"
        f"    if-eqz {tmp_reg}, :cond_5\n\n"
        f"    :cond_local_apply\n"
        f"    new-instance {tmp_reg}, Lorg/json/JSONObject;\n\n"
        f"    invoke-static {{{avail_reg}}}, Lcom/exvius/local/DataUpdates;->read(Ljava/io/File;)Ljava/lang/String;\n\n"
        f"    move-result-object v6\n\n"
        f"    invoke-direct {{{tmp_reg}, v6}}, Lorg/json/JSONObject;-><init>(Ljava/lang/String;)V\n\n"
        f"    goto :goto_0\n\n"
        f"    :cond_5\n"
        f"    return {ret_reg}"
    )
    print("[完成] DataUpdates.prepareStartup 已启用同次启动自动更新（无需重启或清数据）")
    return body[: m.start()] + replacement + body[m.end() :]


def patch_data_updates(smali_path: Path) -> None:
    """修补 DataUpdates.smali：路径重定向、禁止删包、禁用在线校验/下载并启用同次启动即更新。"""
    text = smali_path.read_text(encoding="utf-8")

    text = replace_method(
        text, "downloadFile",
        lambda body: _patch_redirect_updates(body, "DataUpdates.downloadFile"),
    )

    def patch_fetch_latest(body: str) -> str:
        body = _patch_redirect_updates(body, "DataUpdates.fetchLatest")

        if '"Cannot remove copied latest.json"' not in body:
            print("[跳过] DataUpdates.fetchLatest 已移除 latest.json 删除逻辑")
        else:
            del_pat = re.compile(
                r'([ \t]*)invoke-virtual \{([vp]\d+)\}, Ljava/io/File;->delete\(\)Z\s+'
                r'move-result \2\s+'
                r'if-eqz \2, (:cond_\w+)\s+'
                r'goto (:goto_\w+)\s+'
                r'\3\s+'
                r'new-instance ([vp]\d+), Ljava/io/IOException;\s+'
                r'const-string ([vp]\d+), "Cannot remove copied latest\.json"\s+'
                r'invoke-direct \{\5, \6\}, Ljava/io/IOException;-><init>\(Ljava/lang/String;\)V\s+'
                r'throw \5'
            )
            m = del_pat.search(body)
            if not m:
                raise RuntimeError("DataUpdates.fetchLatest 中未匹配到删除 latest.json 的代码块")
            indent, goto_label = m.group(1), m.group(4)
            print(f"[完成] DataUpdates.fetchLatest 已禁止删除 latest.json (goto {goto_label})")
            body = body[: m.start()] + f"{indent}goto {goto_label}" + body[m.end() :]

        return _patch_fetch_latest_offline_only(body)

    text = replace_method(text, "fetchLatest", patch_fetch_latest)

    def patch_clear_download(body: str) -> str:
        if "->delete()Z" not in body and '".verified"' not in body:
            print("[跳过] DataUpdates.clearDownload 已移除自动删除分包逻辑")
            return body

        clr_pat = re.compile(
            r'(?:[ \t]*\.line \d+\s+)?'
            r'[ \t]*invoke-static \{([vp]\d+), ([vp]\d+), ([vp]\d+)\}, Lcom/exvius/local/DataUpdates;->downloadFile\(Landroid/content/Context;Ljava/lang/String;Ljava/lang/String;\)Ljava/io/File;\s+'
            r'move-result-object ([vp]\d+)\s+'
            r'invoke-virtual \{\4\}, Ljava/io/File;->delete\(\)Z\s+'
            r'(?:\.line \d+\s+)?'
            r'const-string ([vp]\d+), "\.verified"\s+'
            r'invoke-static \{\1, \2, \5\}, Lcom/exvius/local/DataUpdates;->downloadFile\(Landroid/content/Context;Ljava/lang/String;Ljava/lang/String;\)Ljava/io/File;\s+'
            r'move-result-object ([vp]\d+)\s+'
            r'invoke-virtual \{\6\}, Ljava/io/File;->delete\(\)Z[ \t]*\n?'
        )
        m = clr_pat.search(body)
        if not m:
            raise RuntimeError("DataUpdates.clearDownload 中未匹配到自动删除 .zip/.verified 代码块")
        print("[完成] DataUpdates.clearDownload 已禁止自动删除 .zip 分包")
        return body[: m.start()] + body[m.end() :]

    text = replace_method(text, "clearDownload", patch_clear_download)
    text = replace_method(text, "validate", _patch_validate_remove_github_url)

    if re.search(r"^\.method\b[^\n]*\bonline\(", text, flags=re.MULTILINE):
        text = replace_method(
            text, "online",
            lambda body: _patch_method_return_false(body, "DataUpdates.online"),
        )
    if re.search(r"^\.method\b[^\n]*\bdownloadApp\(", text, flags=re.MULTILINE):
        text = replace_method(
            text, "downloadApp",
            lambda body: _patch_method_throw_offline(
                body,
                "DataUpdates.downloadApp",
                _to_smali_str("目前為純離線版，已關閉線上更新。"),
            ),
        )
    if re.search(r"^\.method\b[^\n]*\bresumableDownload\(", text, flags=re.MULTILINE):
        text = replace_method(
            text, "resumableDownload",
            lambda body: _patch_method_throw_offline(
                body,
                "DataUpdates.resumableDownload",
                _to_smali_str("找不到離線資源分包或檔案不完整：請核對 /sdcard/Download/updates/ 中的分包檔案。"),
            ),
        )
    if re.search(r"^\.method\b[^\n]*\bprepareStartup\(", text, flags=re.MULTILINE):
        text = replace_method(text, "prepareStartup", _patch_prepare_startup_immediate_local)

    text, du_cnt = _replace_smali_const_strings(text, _DATA_UI_STRINGS_ZH, "DataUpdates.smali")
    if du_cnt:
        print(f"[完成] DataUpdates.smali 已漢化潤色 {du_cnt} 處提示文本")
    smali_path.write_text(text, encoding="utf-8")


def patch_data_download_activity(smali_path: Path) -> None:
    """修补 DataDownloadActivity.smali：在 onCreate 最前面检查并引导授予所有文件访问权限。"""
    text = smali_path.read_text(encoding="utf-8")

    def patch_on_create(body: str) -> str:
        if "->checkAllFilesPermission(Landroid/app/Activity;)Z" in body:
            print("[跳过] DataDownloadActivity.onCreate 已插入权限检查调用")
            return body

        super_pat = re.compile(
            r'([ \t]*invoke-super \{p0, p1\}, L[^;]+;->onCreate\(Landroid/os/Bundle;\)V[ \t]*\n)'
        )
        body_updated = ensure_min_locals(body, 1, "DataDownloadActivity.onCreate")
        m = super_pat.search(body_updated)
        if not m:
            raise RuntimeError("DataDownloadActivity.onCreate 中未找到 invoke-super onCreate")

        hook = (
            "\n"
            "    invoke-static {p0}, Lcom/exvius/local/DataDownloadActivity;->checkAllFilesPermission(Landroid/app/Activity;)Z\n\n"
            "    move-result v0\n\n"
            "    if-nez v0, :cond_perm_ok\n\n"
            "    return-void\n\n"
            "    :cond_perm_ok\n"
        )
        print("[完成] DataDownloadActivity.onCreate 已插入所有文件访问权限检查")
        return body_updated[: m.end()] + hook + body_updated[m.end() :]

    text = replace_method(text, "onCreate", patch_on_create)

    if ".method private static checkAllFilesPermission(Landroid/app/Activity;)Z" in text:
        print("[跳过] DataDownloadActivity 已包含 checkAllFilesPermission 方法")
    else:
        text = text.rstrip() + "\n\n" + CHECK_ALL_FILES_METHOD + "\n"
        print("[完成] DataDownloadActivity 已添加 checkAllFilesPermission 方法")

    text, dl_cnt = _replace_smali_const_strings(text, _DATA_UI_STRINGS_ZH, "DataDownloadActivity.smali")
    if dl_cnt:
        print(f"[完成] DataDownloadActivity.smali 已漢化潤色 {dl_cnt} 處介面與報錯文案")
    smali_path.write_text(text, encoding="utf-8")


def _to_smali_str(text: str) -> str:
    """將文本安全轉義爲 Smali const-string 字面量（非 ASCII 使用 \\uXXXX）。"""
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            continue
        elif ord(ch) < 0x20 or ord(ch) > 0x7E:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


_DATA_UI_STRINGS_ZH: dict[str, str] = {
    # DataDownloadActivity
    "Preparing the complete game data download.\nAfter setup, you can play offline.":
        "正在初始化离线游戏资源，\n导入完成后即可随时离线游玩。",
    "Retry": "重试",
    "Play offline": "离线进入",
    "Checking for game data...": "正在校验本地游戏资源...",
    "Checking for updates...": "正在检查本地资源更新...",
    "The game assets could not be opened. Connect to the internet and tap Retry to repair them.":
        "未能读取到本地游戏资源。\n请确认已将完整资源包放入 /sdcard/Download/updates/ 并授予存储权限后点击「重试」。",
    "Android could not open the app installer. Please retry.": "无法调起系统安装程序，请点击重试。",
    "App update ready. Install it, then reopen Exvius.": "更新包已就绪，请先完成安装后再重新打开游戏。",
    "Install app update": "安装更新",
    "Fully close Exvius and reopen it to finish installing game data.":
        "资源已准备就绪，请彻底关闭并重启游戏以完成载入。",
    # DataUpdates
    "Offline mode: /sdcard/Download/updates/latest.json is missing or invalid.":
        "未找到离线资源清单：请确认手机目录 /sdcard/Download/updates/ 下存在有效的 latest.json。",
    "Offline mode: local pack zip missing or size mismatch in /sdcard/Download/updates.":
        "找不到离线资源分包或文件不完整：请核对 /sdcard/Download/updates/ 中的分包文件。",
    "Offline mode: online APK update is disabled.":
        "当前为纯离线版，已关闭在线更新。",
    "Installing game data (": "正在解压安装资源 (",
    "Checking downloaded game data...": "正在校验资源包完整性...",
    "Download cancelled": "已取消当前操作",
    "Download storage is unavailable": "无法访问本地存储，请检查存储权限是否开启。",
    "Connect to the internet to finish the game data installation.":
        "未检测到完整本地资源，请确认分包已全部放入 /sdcard/Download/updates/。",
    "A game data pack could not be installed. Please retry.":
        "资源分包解压失败，请检查分包是否完整后重试。",
    "Invalid resource registry key": "资源索引信息异常",
    "Cannot finish the game data installation. Please retry.": "资源安装收尾失败，请点击重试。",
    "Cannot save game resource versions": "无法保存资源版本记录",
    "The downloaded game data is incomplete": "本地游戏资源不完整",
    "The downloaded game data is incomplete. Please retry.": "游戏资源不完整，请补全分包后点击重试。",
    "Update unavailable: ": "暂无可用更新: ",
    "Game data could not be downloaded. Please retry.": "未能获取游戏资源，请检查文件后重试。",
    "Game data verification failed. Please retry.": "资源校验未通过，分包可能已损坏，请重新拷贝后重试。",
    "Downloaded file has the wrong size. Please retry.": "资源包大小与清单不符，请确认拷贝完整后重试。",
    "Cannot create update folder": "无法创建更新目录",
    "Cannot save update information": "无法写入更新信息",
    "Cannot remove the app update. Please retry.": "无法清理旧安装包缓存，请重试。",
    "The app update file is missing. Please retry.": "找不到更新安装包文件，请重试。",
    "The app update is no longer available. Please retry.": "更新安装包已失效，请重试。",
    "Cannot clear the finished update. Please retry.": "无法清除已完成的更新缓存，请重试。",
    "A newer Exvius app is required for this update.": "当前客户端版本过低，请先更新游戏 APK。",
    "Fully close Exvius and reopen it to install the update.": "资源更新已就绪，请彻底关闭游戏并重新打开以生效。",
    "Update information is too large": "更新清单文件体积异常",
    "The game data connection closed early": "资源读取意外中断",
    "Game data server returned HTTP ": "资源请求返回异常状态码 HTTP ",
    "measuring speed": "正在测速",
    "Invalid app update information": "更新包信息格式无效",
    "Invalid data pack information": "分包信息格式无效",
    "Invalid data pack list": "分包列表格式无效",
    "Unsupported update information": "不支持的更新清单格式",
    "Downloading game data\nPack ": "正在导入游戏资源\n第 ",
    " of ": " / ",
    "Startup update check skipped: ": "跳过启动更新检查: ",
    # DataPack
    "Unsupported game data path": "不支持的资源文件路径",
    "Data pack path escapes game storage": "资源包内存在越界路径，已拦截",
    "Unsupported data pack entry": "资源包内包含不支持的条目类型",
    "Invalid data pack path": "资源包内文件路径无效",
    "Invalid data pack directory": "资源包目录路径无效",
    "Cannot create game folder": "无法创建游戏资源目录，请检查存储空间与权限",
    "Invalid expanded file size": "解压文件体积异常",
    "Cannot finish installing game file": "写入游戏资源文件失败，请检查剩余空间",
    "Incomplete game file": "解压出的资源文件不完整",
    "Data pack size does not match": "分包大小校验失败",
    "Data pack has too many entries": "分包内文件数量超出限制",
}

_SAVE_UI_STRINGS_ZH: dict[str, str] = {
    # SaveSlots & SaveTransferActivity 主界面菜單/按鈕/稱號
    "Manage saves": "存档管理",
    "Save management": "存档管理",
    "Save transfer": "存档导入/导出",
    "New save": "新建存档",
    "Export save": "导出存档",
    "Import save": "导入存档",
    "Rename save": "重命名存档",
    "Delete save": "删除存档",
    "Slot ": "存档位 ",
    "Import ": "待导入存档：",
    "New profile: ": "新建并导入：",
    "Replace ": "确定覆盖 ",
    "Delete ": "确定删除 ",
    " with ": "，替换为 ",
    "? A recovery copy will be kept.": " 吗？系统将自动保留原存档的备份。",
    "Permanently delete ": "确定要永久删除 ",
    " and its client data?": " 及其关联的本地游戏数据吗？删除后将无法恢复。",
    "Save exported": "存档导出成功",
    "Exported to Download/Exvius Saves/": "已导出至手机目录：Download/Exvius Saves/",
    "Renamed to ": "已更名为 ",
    "Save renamed": "重命名成功",
    # SaveSlots 校驗與錯誤提示
    "Enter a profile name": "请输入存档名称",
    "Use up to 14 characters": "存档名称最多支持 14 个字符",
    "Save entry is too large": "存档名称长度超出限制",
    "The loaded profile cannot be deleted": "无法删除当前正在使用的存档，请先切换至其他存档。",
    "Deletion was not confirmed": "未确认删除操作，已取消。",
    "Save management is already pending": "存档操作正在进行中，请稍候。",
    "Save selection was not initialized": "存档管理器尚未初始化",
    "Game activity is unavailable": "无法获取当前游戏界面",
    "Unable to create save directory": "无法创建存档目录，请检查存储权限",
    "Unable to delete profile file": "删除存档文件失败",
    "Unable to flush save preferences": "保存本地配置失败",
    "Unable to open save catalogue. Existing save files are preserved.": "读取存档列表失败，原有存档文件已完好保留。",
    "Unable to identify game process": "无法识别当前游戏进程",
    "Unable to restart game": "未能自动重启游戏，请手动重开应用",
    "Unable to prepare save switch": "准备切换存档失败",
    "Unexpected file in profile folder; files preserved": "存档目录存在异常文件，为保安全已原样保留。",
    "Unable to reach game thread": "无法同步游戏主线程状态",
    "Profile is unavailable": "所选存档不存在或当前不可用。",
    "Unable to create save slot": "新建存档位失败",
    "Save slot is unavailable": "当前存档位不可用",
    "Invalid slot label": "存档名称格式无效",
    "Invalid slot identifier": "存档位编号无效",
    "Missing selected slot": "未选择任何存档位",
    "Invalid slot count": "存档位数量上限异常",
    "Unknown save catalogue": "无法识别的存档索引数据",
    # SaveTransferActivity 導入導出與校驗提示
    "Unrecognized campaign version": "存档版本号无法识别，可能来自不兼容的游戏版本。",
    "Missing campaign": "压缩包内缺少核心存档文件 (campaign.json)。",
    "Campaign is not readable by the native engine": "核心存档格式异常，无法被游戏引擎读取。",
    "Unknown save action": "不支持的存档操作类型",
    "Return to the game and reopen save transfer": "请返回游戏后重新打开存档管理界面。",
    "Save integrity check failed": "存档完整性校验未通过，文件可能已损坏或被修改。",
    "Unrecognized save archive": "无法识别的存档压缩包格式。",
    "Damaged ZIP entry": "存档压缩包条目已损坏",
    "Invalid ZIP entry length": "存档压缩包条目大小异常",
    "Unsupported or duplicate ZIP entry": "存档压缩包内存在重复或不支持的文件",
    "Unexpected optional store": "存档内包含未知附加配置",
    "Invalid save payload": "存档内容格式无效",
    "An import is already pending": "已有待处理的导入操作，请先完成或重启游戏。",
    "Destination was not confirmed": "未确认导入目标存档位",
    "Invalid import destination": "无效的导入目标存档位",
    "Unable to prepare export. Your save has not changed.": "准备导出失败，当前存档未作任何修改。",
    "Unable to prepare import. Your save has not changed. ": "准备导入失败，当前存档未作任何修改：",
    "Unable to finish save management. Your save has not changed. ": "未能完成存档管理操作，当前存档未受影响：",
    "Unable to write export. Your save has not changed.": "写入导出文件失败，当前存档未作任何修改。",
    "Unable to remove export staging": "清理导出临时文件失败",
    "Unable to create export folder": "无法创建导出文件夹，请检查存储权限",
    "Download access is unavailable": "无法访问手机 Download 目录，请检查存储权限",
    "Unable to create export": "创建导出压缩包失败",
    "Unable to publish export": "写入导出目录失败",
    "Unable to read the exported filename": "无法读取导出文件名",
    "Output document is unavailable": "无法访问输出文件",
    "Unable to open import picker": "无法打开系统文件选择器",
    "Unable to open import": "无法读取所选存档文件",
    "Unable to transfer save: ": "存档传输失败：",
    "Unable to create import staging": "无法创建导入临时目录",
    "Unable to finish import recovery": "导入失败后的备份恢复未能完成",
    "Incomplete staged save": "待导入的暂存存档不完整",
    "Recovery destination is outside game data": "备份恢复路径异常，已拦截",
    "Unable to clear replaced store": "清理旧配置缓存失败",
    "Unable to clear replaced preference backup": "清理旧配置备份失败",
    "Unable to clear staged store": "清理暂存配置失败",
    "Unable to clean import staging": "清理导入暂存区失败",
    "Unable to inspect import staging": "检查导入暂存区失败",
    "External preference entity": "配置文件包含外部实体引用，已拦截",
    "Unsupported preference encoding": "不支持的配置文件编码格式",
    "Invalid preference text": "配置文件文本格式异常",
    "Invalid nested preference value": "配置文件嵌套值格式异常",
    "Unknown preference type": "未知的配置项类型",
    "Invalid preference set value": "配置集合项值无效",
    "Invalid preference set": "配置集合格式无效",
    "Invalid boolean preference": "布尔配置值无效",
    "Invalid string preference": "文本配置值无效",
    "Invalid preference key": "配置项键名无效",
    "Invalid preference map": "配置表结构无效",
    "Unsupported preference declaration": "不支持的配置文件头声明",
    # SaveRestartActivity
    "Unexpected game process": "游戏进程状态异常，请手动重开应用",
    "The previous game process has not stopped": "原游戏进程尚未完全关闭，请稍候再试",
    "The previous game process has not exited": "等待原游戏进程退出超时，请手动重启",
    "Unable to inspect game process": "无法检查游戏进程状态",
    "Invalid game process": "无效的游戏进程信息",
}


def _replace_smali_const_strings(text: str, mapping: dict[str, str], label: str) -> tuple[str, int]:
    """按精确 Smali const-string 字面量映射执行原地 Unicode 转义替换，绝不误改内部键名。"""
    escaped_map = {
        _to_smali_str(k): _to_smali_str(v)
        for k, v in mapping.items()
    }
    pat = re.compile(r'(const-string(?:/jumbo)? [vp]\d+, )"((?:\\.|[^"\\])*)"')
    count = 0

    def _sub(m: re.Match[str]) -> str:
        nonlocal count
        orig_lit = m.group(2)
        if orig_lit in escaped_map:
            count += 1
            return f'{m.group(1)}"{escaped_map[orig_lit]}"'
        # 兼容部分文件裏保留原始字面換行/未轉義字符的情況
        if orig_lit in mapping:
            count += 1
            return f'{m.group(1)}"{_to_smali_str(mapping[orig_lit])}"'
        return m.group(0)

    updated = pat.sub(_sub, text)
    return updated, count


def patch_save_ui_smali(decompiled_dir: Path) -> None:
    """全面汉化并润色 Android 存档管理界面（SaveSlots、SaveTransferActivity、SaveRestartActivity）。"""
    total = 0
    for rel in (
        "com/exvius/local/SaveSlots.smali",
        "com/exvius/local/SaveTransferActivity.smali",
        "com/exvius/local/SaveRestartActivity.smali",
    ):
        try:
            sm = find_smali_file(decompiled_dir, rel)
        except FileNotFoundError:
            continue
        raw = sm.read_text(encoding="utf-8")
        new_raw, cnt = _replace_smali_const_strings(raw, _SAVE_UI_STRINGS_ZH, sm.name)
        if cnt:
            sm.write_text(new_raw, encoding="utf-8")
            total += cnt
            print(f"[完成] {sm.name} 已润色汉化 {cnt} 处存档界面文案")
        else:
            print(f"[跳过] {sm.name} 存档界面文案已处理")
    if total:
        print(f"[汇总] 存档管理界面共完成 {total} 处地道中文替换")


def patch_data_pack(smali_path: Path) -> None:
    """汉化并润色 DataPack.smali 中的解压校验报错信息。"""
    raw = smali_path.read_text(encoding="utf-8")
    new_raw, cnt = _replace_smali_const_strings(raw, _DATA_UI_STRINGS_ZH, smali_path.name)
    if cnt:
        smali_path.write_text(new_raw, encoding="utf-8")
        print(f"[完成] {smali_path.name} 已汉化润色 {cnt} 处解压校验文案")



def _slot_alt_pat(orig_slot: bytes, zh_text: str) -> bytes:
    """构造同时匹配原文槽位与已汉化 NUL 填充槽位的定长字节正则片段。"""
    zh_bytes = zh_text.encode("utf-8")
    if len(zh_bytes) >= len(orig_slot):
        raise RuntimeError(f"汉化文案超出槽位上限: {zh_text!r} ({len(zh_bytes)} >= {len(orig_slot)})")
    patched = zh_bytes + b"\x00" * (len(orig_slot) - len(zh_bytes))
    return b"(?:" + re.escape(orig_slot) + b"|" + re.escape(patched) + b")"



def _apply_rodata_dropdown_patches(data: bytearray) -> tuple[int, int]:
    """基於 .rodata 連續表結構與唯一上下文自動定位並原地漢化客戶端原生篩選與禮包字符串。"""
    applied = 0
    skipped = 0

    def _patch_slot_group(
        group_name: str,
        slots: tuple[tuple[str, bytes, str], ...],
        expected_hits: int = 1,
        prefix_pat: bytes = b"",
        suffix_pat: bytes = b"",
    ) -> None:
        nonlocal applied, skipped
        mid_pat = b"".join(
            b"(?P<" + sname.encode("ascii") + b">" + _slot_alt_pat(orig, zh) + b")"
            for sname, orig, zh in slots
        )
        matches = list(re.finditer(prefix_pat + mid_pat + suffix_pat, data, flags=re.DOTALL))
        if len(matches) != expected_hits:
            raise RuntimeError(
                f"libgame.so .rodata 字符串組 {group_name} 匹配數異常: {len(matches)} (期望 {expected_hits})"
            )
        for m in matches:
            for sname, orig, zh in slots:
                zh_b = zh.encode("utf-8")
                patched = zh_b + b"\x00" * (len(orig) - len(zh_b))
                start, end = m.span(sname)
                if bytes(data[start:end]) == patched:
                    skipped += 1
                else:
                    data[start:end] = patched
                    applied += 1

    # 1. 次元夾縫 Filter 連續 8 槽（實時表 + 備用表共 2 處，連續 128 字節）
    _patch_slot_group(
        "vortex_filter",
        (
            ("vortex_all",       b"All Events\x00\x00\x00\x00\x00\x00",       "全部活动"),
            ("vortex_permanent", b"Permanent\x00\x00\x00\x00\x00\x00\x00",    "常驻"),
            ("vortex_s1",        b"Season 1\x00\x00\x00\x00\x00\x00\x00\x00", "第1季"),
            ("vortex_s2",        b"Season 2\x00\x00\x00\x00\x00\x00\x00\x00", "第2季"),
            ("vortex_s3",        b"Season 3\x00\x00\x00\x00\x00\x00\x00\x00", "第3季"),
            ("vortex_s4",        b"Season 4\x00\x00\x00\x00\x00\x00\x00\x00", "第4季"),
            ("vortex_collab",    b"Collab\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00", "联动"),
            ("vortex_other",     b"Other Events\x00\x00\x00\x00",             "其他活动"),
        ),
        expected_hits=2,
    )

    # 2. 交換商店 賽季下拉連續 8 槽（唯一 128 字節塊）
    _patch_slot_group(
        "shop_season",
        (
            ("season_all",       b"All Seasons\x00\x00\x00\x00\x00",          "全部赛季"),
            ("season_permanent", b"Permanent\x00\x00\x00\x00\x00\x00\x00",    "常驻"),
            ("season_s1",        b"Season 1\x00\x00\x00\x00\x00\x00\x00\x00", "第1季"),
            ("season_s2",        b"Season 2\x00\x00\x00\x00\x00\x00\x00\x00", "第2季"),
            ("season_s3",        b"Season 3\x00\x00\x00\x00\x00\x00\x00\x00", "第3季"),
            ("season_s4",        b"Season 4\x00\x00\x00\x00\x00\x00\x00\x00", "第4季"),
            ("season_collab",    b"Collab\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00", "联动"),
            ("season_other",     b"Other\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00", "其他"),
        ),
    )

    # 3. 交換商店 獎勵類型下拉連續 5 槽（唯一 80 字節塊）
    _patch_slot_group(
        "exchange_types",
        (
            ("ex_all",       b"All Exchanges\x00\x00\x00",                "全部交换"),
            ("ex_units",     b"Units\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00", "兵员"),
            ("ex_fragments", b"Fragments\x00\x00\x00\x00\x00\x00\x00",    "碎片"),
            ("ex_cards",     b"Vision Cards\x00\x00\x00\x00",             "幻兵卡"),
            ("ex_equipment", b"Equipment\x00\x00\x00\x00\x00\x00\x00",    "装备"),
        ),
    )

    # 4. 頂欄按鈕前綴（嚴格按上下文唯一錨定）
    for gname, prefix, orig, zh, suffix in (
        ("hdr_filter",  b"summon?\x00",                 b"Filter\x00",          "筛选",     b"url\x00"),
        ("hdr_rewards", b"L_SUMMON_GROUP_UI_ERROR\x00", b"Rewards: \x00",       "奖励：",   b"outside\x00"),
        ("hdr_season",  b"native ranking parser\x00",   b"Season: \x00",        "赛季: ",   b"Exchange Shop\x00"),
        ("hdr_all",     b"Summon Limit Reached\x00",    b"All\x00",             "全",       b"header\x00"),
        ("save_btn",    b"  \xe2\x96\xbc\x00",          b"Manage save\x00",     "多存档",   b"13GachaTopScene\x00"),
        ("save_menu",   b"\x18",                        b"Manage saves\x00",    "存档管理", b"\x00" * 10 + b"\x14Bug Report\x00"),
        ("save_win",    b"ui/window/windowR.png\x00",   b"Save management\x00", "存档管理", b"LOCAL_NATIVE_FILE_MISSING path=\x00"),
        (
            "save_new",
            b"INFO_TITLE_LONG_NEW\x00",
            b"New save\x00",
            "新建",
            (b',"season_header":{"enabled":true\x00', b',"store_id":%d\x00'),
        ),
    ):
        suf_pat = (
            b"(?:" + b"|".join(re.escape(s) for s in suffix) + b")"
            if isinstance(suffix, tuple)
            else re.escape(suffix)
        )
        _patch_slot_group(gname, ((gname, orig, zh),), prefix_pat=re.escape(prefix), suffix_pat=suf_pat)

    # 6. 商店内置礼包名称表 + 独立结构体字面量
    for gname, prefix, orig, zh, suffix in (
        ("bundle_990000001",     b"990000001\x00",                  b"2,000 Friend Points\x00",               "2,000 友情点数", b"990000101\x00"),
        ("bundle_990000001_row", b"\x00" * 24,                      b"2,000 Friend Points" + b"\x00" * 21,    "2,000 友情点数", b"0\x00\x00\x00"),
        ("bundle_990000101",     b"990000101\x00",                  b"Early Bird Offer\x00",                  "早鸟特惠包",     b"990000102\x00"),
        ("bundle_990000101_lit", b"missing_archive\x00equip\x00",   b"Early Bird Offer\x00",                  "早鸟特惠包",     b"reward_target_master\x00"),
        ("bundle_990000102",     b"990000102\x00",                  b"Iron Chest of Abundance\x00",           "富裕精铁宝箱",   b"990000103\x00"),
        ("bundle_990000103",     b"990000103\x00",                  b"Knight Training Package\x00",           "骑士训练礼包",   b"990000104\x00"),
        ("bundle_990000104",     b"990000104\x00",                  b"Bundle of Enhancement\x00",             "强化礼包",       b"990000105\x00"),
        ("bundle_990000105",     b"990000105\x00",                  b"Bundle of Riches\x00",                  "富豪礼包",       b"990000106\x00"),
        ("bundle_990000106",     b"990000106\x00",                  b"Bundle of Replenishment\x00",           "体力恢复礼包",   b"990000107\x00"),
    ):
        _patch_slot_group(gname, ((gname, orig, zh),), prefix_pat=re.escape(prefix), suffix_pat=re.escape(suffix))

    return applied, skipped


def _load_ndjson_zh_map(ndjson_path: Path, prefixes: tuple[str, ...]) -> dict[str, str]:
    """从 work/text_decoded/*.ndjson 读取指定前缀的 KEY->中文首列映射。"""
    out: dict[str, str] = {}
    if not ndjson_path.is_file():
        return out
    for ln in ndjson_path.read_text(encoding="utf-8").splitlines():
        if not ln:
            continue
        obj = json.loads(ln)
        k = obj.get("key", "")
        vals = obj.get("v") or []
        if not vals:
            continue
        for pfx in prefixes:
            if k.startswith(pfx):
                out[k[len(pfx) :]] = str(vals[0]).strip()
                break
    return out


def _patch_single_embedded_table(
    data: bytearray,
    name: str,
    first_key: bytes,
    first_val_prefix: bytes,
    extra_sig: bytes,
    zh_dict: dict[str, str],
) -> tuple[int, int]:
    """按结构特征自定位并去重汉化 libgame.so 内嵌的 (string_pool, uint32_offsets) C++ 查表结构。"""
    if not zh_dict:
        return 0, 0

    orig_sig = (
        first_key + b"\x00" + first_val_prefix + (b"\x00" + extra_sig if extra_sig else b"")
    )
    zh_v0 = zh_dict.get(first_key.decode("utf-8", "ignore"))
    hits = [m.start() for m in re.finditer(re.escape(orig_sig), data)]
    if not hits:
        if zh_v0:
            patched_sig = first_key + b"\x00" + zh_v0.encode("utf-8") + b"\x00"
            if data.find(patched_sig) >= 0:
                return 0, 1
        return 0, 0
    if len(hits) != 1:
        raise RuntimeError(f"libgame.so 内嵌词表 {name} 特征命中数异常: {len(hits)}")

    pool_start = hits[0]
    off1 = len(first_key) + 1
    v0_end = data.index(0, pool_start + off1)
    off2 = (v0_end - pool_start) + 1
    idx_hdr = struct.pack("<3I", 0, off1, off2)

    # 跳過首組後順掃可打印/UTF-8 串池以縮小搜索範圍，再精準對齊定位 offsets 數組起點
    scan = pool_start
    while scan < len(data):
        nxt = data.find(b"\x00", scan)
        if nxt < 0 or nxt - scan > 512:
            break
        if scan == nxt:
            break
        scan = nxt + 1
    idx_start = data.find(idx_hdr, scan, min(len(data), scan + 64))
    if idx_start < 0:
        raise RuntimeError(f"libgame.so 内嵌词表 {name} 找不到紧邻的 uint32 偏移索引头")

    pool_cap = idx_start - pool_start
    pool_orig = bytes(data[pool_start:idx_start])

    offs: list[int] = []
    pos = idx_start
    prev = -1
    while pos + 4 <= len(data):
        v = struct.unpack_from("<I", data, pos)[0]
        if v >= pool_cap or (offs and v <= prev):
            break
        offs.append(v)
        prev = v
        pos += 4
    if len(offs) % 2 == 1:
        offs.pop()
    if len(offs) < 4:
        raise RuntimeError(f"libgame.so 内嵌词表 {name} 偏移项过少: {len(offs)}")

    dedup: dict[bytes, int] = {}
    chunks: list[bytes] = []
    new_offs: list[int] = []
    cur = 0
    replaced = 0

    for i in range(0, len(offs), 2):
        ko, vo = offs[i], offs[i + 1]
        kb = pool_orig[ko : pool_orig.index(0, ko)]
        vb_orig = pool_orig[vo : pool_orig.index(0, vo)]
        k_str = kb.decode("utf-8", "replace")
        zh_val = zh_dict.get(k_str)
        vb = zh_val.encode("utf-8") if zh_val else vb_orig
        if vb != vb_orig:
            replaced += 1
        for item in (kb, vb):
            off = dedup.get(item)
            if off is None:
                off = cur
                dedup[item] = off
                chunks.append(item + b"\x00")
                cur += len(item) + 1
            new_offs.append(off)

    new_pool = b"".join(chunks)
    if len(new_pool) > pool_cap:
        raise RuntimeError(
            f"libgame.so 内嵌词表 {name} 去重后仍超出原串池容量: {len(new_pool)} > {pool_cap}"
        )

    data[pool_start:idx_start] = new_pool + b"\x00" * (pool_cap - len(new_pool))
    idx_end = idx_start + len(offs) * 4
    data[idx_start:idx_end] = struct.pack(f"<{len(new_offs)}I", *new_offs)
    return replaced, 0


def _patch_embedded_cpp_text_tables(data: bytearray, work_dir: Path | None) -> tuple[int, int, int]:
    """将 work/text_decoded/*.ndjson 中的简中怪物名/技能名同步写入 libgame.so 内嵌 C++ 词表。"""
    wdir = work_dir or (ROOT_DIR / "work")
    nd_dir = wdir / "text_decoded"
    if not nd_dir.is_dir():
        return 0, 0, 0

    m_mon = _load_ndjson_zh_map(nd_dir / "F_TEXT_MONSTER_NAME.ndjson", ("MST_MONSTER_NAME_",))
    m_msk = _load_ndjson_zh_map(nd_dir / "F_TEXT_MONSTER_SKILL_NAME.ndjson", ("MST_MONSTER_SKILL_NAME_",))
    m_abn = _load_ndjson_zh_map(nd_dir / "F_TEXT_ABILITY_NAME.ndjson", ("MST_ABILITY_NAME_",))
    m_abs = _load_ndjson_zh_map(
        nd_dir / "F_TEXT_ABILITY_EXPLAIN_SHORT.ndjson",
        ("MST_ABILITY_EXPLAIN_SHORT_", "MST_ABILITY_SHORTDESCRIPTION_"),
    )

    specs = (
        ("monster_names", b"1000000700", b"Raegen", b"1000000700A\x00Raegen\x00", m_mon),
        ("monster_names_alt", b"883010100", b"Dive Talon", b"883010100A\x00Dive Talon\x00", {**m_msk, **m_mon}),
        ("ability_names_small", b"1005091", b"Violent Storm", b"1005130\x00", m_abn),
        ("ability_explain_small", b"1005091", b"Magic water damage (100x, MAG)", b"", m_abs),
        ("ability_names_large", b"110060", b"Banish", b"110070\x00Cura\x00", {**m_abn, **m_msk}),
    )

    total_replaced = patched_tables = skipped_tables = 0
    for tname, fk, fv, es, zmap in specs:
        rep, skp = _patch_single_embedded_table(data, tname, fk, fv, es, zmap)
        if rep:
            total_replaced += rep
            patched_tables += 1
        elif skp:
            skipped_tables += 1
    return total_replaced, patched_tables, skipped_tables



def patch_libgame_so(so_path: Path, work_dir: Path | None = None) -> int:
    """对 arm64 libgame.so 执行 .rodata 介面文案与 C++ 内嵌词表汉化。"""
    if not so_path.is_file():
        print(f"[跳过] 找不到 {so_path}")
        return 0
    data = bytearray(so_path.read_bytes())
    str_applied, str_skipped = _apply_rodata_dropdown_patches(data)
    emb_replaced, emb_tables, emb_skipped = _patch_embedded_cpp_text_tables(data, work_dir)
    total_written = str_applied + emb_replaced
    if total_written:
        so_path.write_bytes(data)
    print(
        f"[完成] libgame.so 汉化补丁: 文案(+{str_applied}/已有{str_skipped}) | "
        f"内嵌词表(+{emb_replaced}条/{emb_tables}张/已有{emb_skipped}张)"
    )
    return total_written


def patch_decompiled_dir(decompiled_dir: Path, work_dir: Path | None = None) -> None:
    """对 apktool 解包目录依次执行 Manifest、DataUpdates、DataDownloadActivity、存档界面 Smali 与 SO 汉化。"""
    manifest = decompiled_dir / "AndroidManifest.xml"
    if not manifest.is_file():
        raise FileNotFoundError(f"找不到 {manifest}")
    patch_manifest(manifest)

    data_updates = find_smali_file(decompiled_dir, "com/exvius/local/DataUpdates.smali")
    print(f"[定位] {data_updates}")
    patch_data_updates(data_updates)

    try:
        data_pack = find_smali_file(decompiled_dir, "com/exvius/local/DataPack.smali")
        patch_data_pack(data_pack)
    except FileNotFoundError:
        pass

    activity = find_smali_file(decompiled_dir, "com/exvius/local/DataDownloadActivity.smali")
    print(f"[定位] {activity}")
    patch_data_download_activity(activity)
    patch_save_ui_smali(decompiled_dir)

    so_path = decompiled_dir / "lib" / "arm64-v8a" / "libgame.so"
    patch_libgame_so(so_path, work_dir=work_dir)


def build_apktool_cmd(apktool_path: str) -> list[str]:
    """根据扩展名构造调用 apktool（.jar 通过 java -jar，脚本/可执行文件直接调用）的命令前缀。"""
    if apktool_path.lower().endswith(".jar"):
        java = shutil.which("java")
        if not java:
            raise RuntimeError("使用 apktool.jar 需要系统已安装 java")
        return [java, "-jar", apktool_path]
    return [apktool_path]


def sign_apk(
    unsigned_apk:  Path,
    out_apk:       Path,
    signer_path:   str,
    zipalign_path: str | None,
    keystore:      Path,
    ks_alias:      str,
    ks_pass:       str,
) -> None:
    """使用 uber-apk-signer 或 Android SDK zipalign+apksigner 对回编后的 APK 对齐并签名。"""
    out_apk.parent.mkdir(parents=True, exist_ok=True)
    ensure_keystore(keystore, ks_alias, ks_pass)

    if signer_path.lower().endswith("uber-apk-signer.jar") or "uber-apk-signer" in Path(signer_path).name.lower():
        java = shutil.which("java")
        if not java:
            raise RuntimeError("运行 uber-apk-signer.jar 需要系统已安装 java")
        with tempfile.TemporaryDirectory(prefix="ffbe_sign_") as tmp_dir:
            cmd = [
                java, "-jar", signer_path,
                "--apks",    str(unsigned_apk),
                "--out",     tmp_dir,
                "--ks",      str(keystore),
                "--ksAlias", ks_alias,
                "--ksPass",  ks_pass,
                "--ksKeyPass", ks_pass,
            ]
            run_cmd(cmd, "对齐并签名 APK (uber-apk-signer)")
            signed_files = list(Path(tmp_dir).glob("*.apk"))
            if not signed_files:
                raise RuntimeError("uber-apk-signer 未生成签名后的 APK")
            shutil.move(str(signed_files[0]), str(out_apk))
        return

    # 使用 Android SDK zipalign + apksigner
    aligned_apk = unsigned_apk
    if zipalign_path:
        aligned_apk = unsigned_apk.with_name(unsigned_apk.stem + "_aligned.apk")
        run_cmd([zipalign_path, "-f", "-p", "4", str(unsigned_apk), str(aligned_apk)], "zipalign 4字节对齐")
    else:
        print("[警告] 未找到 zipalign，跳过对齐直接签名（Android 11+ 可能要求对齐）")

    sign_cmd = (
        [shutil.which("java") or "java", "-jar", signer_path]
        if signer_path.lower().endswith(".jar")
        else [signer_path]
    )
    sign_cmd += [
        "sign",
        "--ks",           str(keystore),
        "--ks-key-alias", ks_alias,
        "--ks-pass",      f"pass:{ks_pass}",
        "--key-pass",     f"pass:{ks_pass}",
        "--out",          str(out_apk),
        str(aligned_apk),
    ]
    run_cmd(sign_cmd, "签名 APK (apksigner)")


def main() -> None:
    """命令行入口：反编译官方 APK、注入纯离线补丁、回编并签名输出到 release_repack。"""
    ap = argparse.ArgumentParser(
        description="自动修补 FFBE 离线版 APK（MANAGE_EXTERNAL_STORAGE 权限 + 本地 /sdcard/Download/updates 重定向）"
    )
    ap.add_argument("--apk",           default="",                       help="输入官方 APK 路径（默认自动选用 source/apk 下最新 APK）")
    ap.add_argument("--work",          default="",                       help="work 目录（用于向 libgame.so 同步内嵌繁中词表，默认 work/）")
    ap.add_argument("--out",           default="",                       help="输出修补后 APK 路径（默认 release_repack/<原名>-zh-patched.apk）")
    ap.add_argument("--decompiled-dir", default="",                      help="仅对已用 apktool d 解包好的目录执行 Smali/Manifest 修补（调试用）")
    ap.add_argument("--keep-temp",     action="store_true",              help="保留 apktool 临时解包目录以便排查")
    ap.add_argument("--apktool",       default="",                       help="指定 apktool.jar 或 apktool.bat 路径")
    ap.add_argument("--signer",        default="",                       help="指定 uber-apk-signer.jar 或 apksigner 路径")
    ap.add_argument("--zipalign",      default="",                       help="指定 zipalign 路径（配合 apksigner 使用）")
    ap.add_argument("--keystore",      default=str(DEFAULT_KEYSTORE),    help="固定签名密钥库路径（默认 scripts/ffbe_zh.keystore）")
    ap.add_argument("--ks-alias",      default=DEFAULT_KS_ALIAS,         help="密钥库别名")
    ap.add_argument(
        "--ks-pass",
        default=DEFAULT_KS_PASS,
        help="密钥库及私钥密码（也可通过环境变量 FFBE_KS_PASS 设置）",
    )
    args = ap.parse_args()

    if os.environ.get("FFBE_KS_PASS"):
        print("[密钥] 使用环境变量 FFBE_KS_PASS 中指定的密码")

    work_text_dir = Path(args.work) if args.work else (ROOT_DIR / "work")

    if args.decompiled_dir:
        patch_decompiled_dir(Path(args.decompiled_dir), work_dir=work_text_dir)
        print("\n=== 已完成对解包目录的修补 ===")
        return

    apk_path = Path(args.apk) if args.apk else find_latest_apk(ROOT_DIR / "source" / "apk")
    if not apk_path.is_file():
        raise FileNotFoundError(f"找不到输入 APK: {apk_path}")

    out_apk = (
        Path(args.out)
        if args.out
        else (ROOT_DIR / "release_repack" / f"{apk_path.stem}-zh-patched.apk")
    )

    apktool  = find_tool(args.apktool,  ["apktool.bat", "apktool", "apktool.jar"])
    signer   = find_tool(args.signer,   ["uber-apk-signer.jar", "apksigner.bat", "apksigner", "apksigner.jar"])
    zipalign = find_tool(args.zipalign, ["zipalign.exe", "zipalign"])

    missing = []
    if not apktool:
        missing.append("apktool（请将 apktool.jar 或 apktool.bat 放到 scripts\\tools\\，或加入 PATH）")
    if not signer:
        missing.append("签名工具（推荐将 uber-apk-signer.jar 放到 scripts\\tools\\，或配置 Android SDK 的 apksigner + zipalign）")
    if missing:
        raise SystemExit("缺少以下 APK 反编译/签名依赖：\n  - " + "\n  - ".join(missing))

    print(f"输入 APK: {apk_path}")
    print(f"输出 APK: {out_apk}")

    tmp_ctx = None
    if args.keep_temp:
        work_dir = Path(tempfile.mkdtemp(prefix="ffbe_apk_"))
        print(f"临时解包目录（保留）: {work_dir}")
    else:
        tmp_ctx  = tempfile.TemporaryDirectory(prefix="ffbe_apk_")
        work_dir = Path(tmp_ctx.name)

    try:
        dec_dir      = work_dir / "decompiled"
        fw_dir       = work_dir / "framework"
        fw_dir.mkdir(parents=True, exist_ok=True)
        unsigned_apk = work_dir / "unsigned.apk"
        apktool_cmd  = build_apktool_cmd(apktool)

        run_cmd(apktool_cmd + ["d", "-f", "-p", str(fw_dir), str(apk_path), "-o", str(dec_dir)], "反编译 APK (apktool d)")
        patch_decompiled_dir(dec_dir, work_dir=work_text_dir)
        run_cmd(apktool_cmd + ["b", "-p", str(fw_dir), str(dec_dir), "-o", str(unsigned_apk)],  "回编 APK (apktool b)")
        sign_apk(
            unsigned_apk  = unsigned_apk,
            out_apk       = out_apk,
            signer_path   = signer,
            zipalign_path = zipalign,
            keystore      = Path(args.keystore),
            ks_alias      = args.ks_alias,
            ks_pass       = args.ks_pass,
        )
        if not args.out:
            for old_patched in sorted(out_apk.parent.glob("*-zh-patched.apk")):
                if old_patched != out_apk:
                    old_patched.unlink()
                    print(f"[清理旧版] 已删除旧修补 APK: {old_patched.name}")
        print(f"\n=== APK 自动修补与签名完成！输出：{out_apk} ===")
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    main()
