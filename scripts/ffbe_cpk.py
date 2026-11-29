"""
FFBE_localization CPK 格式解析与修补库

提供 CRI CPK 档案的 TOC 解析、CRILAYLA 解压、_sg.txt 文本提取与回写功能。
将原先散落在 patch_event_cpk.py 中的解析逻辑集中为独立模块，消除重复代码。
"""
from __future__ import annotations

import re
import struct
from pathlib import Path

# ──────────────────────────────────────────────────────────────────────────────
# 语言判断工具
# ──────────────────────────────────────────────────────────────────────────────

_CJK_RE   = re.compile(r"[\u4e00-\u9fff]")
_KANA_RE  = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
_VER_RE   = re.compile(r"^Ver\d+_(.+)$")
_TAG_RE   = re.compile(r"<[^>]+>")
_ALPHA_RE = re.compile(r"[A-Za-z]")


def is_zh(text: str) -> bool:
    """判断字符串是否包含中文字符（但不含日文假名）。"""
    return bool(text.strip()) and bool(_CJK_RE.search(text)) and not bool(_KANA_RE.search(text))


def is_valid_en_key(text: str) -> bool:
    """判断英文原文是否适合作为全局跨包词库键（过滤纯符号/无字母/纯标签）。"""
    return bool(_ALPHA_RE.search(_TAG_RE.sub("", text)))


def strip_ver(name: str) -> str:
    """去掉文件名的 Ver<n>_ 前缀，返回基础名称；若无前缀则原样返回。"""
    m = _VER_RE.match(name)
    return m.group(1) if m else name


# ──────────────────────────────────────────────────────────────────────────────
# CRI 底层编解码
# ──────────────────────────────────────────────────────────────────────────────

_XOR_MASK = bytearray()


def _get_xor_mask(length: int) -> bytes:
    """按需生成并缓存 CRI UTF 表头 XOR 掩码（线程/进程内复用）。"""
    cur = len(_XOR_MASK)
    if cur < length:
        m = 0x655F
        for _ in range(cur):
            m = (m * 0x4115) & 0xFFFF
        for _ in range(length - cur):
            _XOR_MASK.append(m & 0xFF)
            m = (m * 0x4115) & 0xFFFF
    return bytes(_XOR_MASK[:length])


def xor_utf(data: bytes) -> bytes:
    """CRI UTF 表头 XOR 混淆/解混淆（原地可逆，使用整块异或加速）。"""
    n = len(data)
    if n == 0:
        return b""
    mask = _get_xor_mask(n)
    return (int.from_bytes(data, "little") ^ int.from_bytes(mask, "little")).to_bytes(n, "little")


def decomp_crilayla(data: bytes) -> bytes:
    """
    解压 CRILAYLA 格式压缩数据。
    若数据不以 'CRILAYLA' 魔数开头则原样返回（非压缩数据）。
    """
    if data[:8] != b"CRILAYLA":
        return data
    uncomp_size, comp_size = struct.unpack("<II", data[8:16])
    out = bytearray(0x100 + uncomp_size)
    out[:0x100] = data[16 + comp_size : 16 + comp_size + 0x100]
    in_pos   = 16 + comp_size - 1
    out_pos  = 0x100 + uncomp_size - 1
    bit_pool = bits_left = 0

    def get_bits(n: int) -> int:
        nonlocal in_pos, bit_pool, bits_left
        res = 0
        while n > 0:
            if bits_left == 0:
                bit_pool = data[in_pos]
                in_pos  -= 1
                bits_left = 8
            take  = min(n, bits_left)
            res   = (res << take) | ((bit_pool >> (bits_left - take)) & ((1 << take) - 1))
            bits_left -= take
            n    -= take
        return res

    while out_pos >= 0x100:
        if get_bits(1) == 0:
            out[out_pos] = get_bits(8)
            out_pos -= 1
        else:
            back_off = get_bits(13) + 3
            length   = 3
            for bits in (2, 3, 5, 8, 8, 8):
                v       = get_bits(bits)
                length += v
                if v != (1 << bits) - 1:
                    break
            else:
                while True:
                    v       = get_bits(8)
                    length += v
                    if v != 255:
                        break
            for _ in range(length):
                out[out_pos] = out[out_pos + back_off]
                out_pos -= 1
    return bytes(out)


# ──────────────────────────────────────────────────────────────────────────────
# CPK TOC 解析器
# ──────────────────────────────────────────────────────────────────────────────

_TYPE_SIZE: dict[int, int] = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 8, 7: 8, 8: 4, 10: 4, 11: 8}
_INT_FMT:   dict[int, str] = {0: ">B", 1: ">b", 2: ">H", 3: ">h", 4: ">I", 5: ">i", 6: ">Q", 7: ">q"}


class _TocParser:
    """
    CRI CPK TOC 区段解析器（内部使用）。
    初始化时解析整个 TOC 表头；后续可通过 iter_rows() 遍历所有行。
    """

    def __init__(self, raw: bytes) -> None:
        self.raw = raw
        toc_idx = raw.find(b"TOC ")
        if toc_idx == -1:
            raise ValueError("CPK 中未找到 TOC 区段")
        toc_sz  = struct.unpack("<Q", raw[toc_idx + 8 : toc_idx + 16])[0]
        toc_raw = raw[toc_idx + 16 : toc_idx + 16 + toc_sz]
        was_enc = toc_raw[:4] != b"@UTF"
        toc     = bytearray(xor_utf(toc_raw) if was_enc else toc_raw)
        if toc[:4] != b"@UTF":
            raise ValueError("UTF 表签名无效")

        rows_off, str_off, _, _ = struct.unpack(">IIII", toc[8:24])
        num_cols, row_len, num_rows = struct.unpack(">HHI", toc[24:32])
        rows_off += 8
        str_off  += 8

        self.toc_idx  = toc_idx
        self.toc_sz   = toc_sz
        self.was_enc  = was_enc
        self.toc      = toc
        self.str_off  = str_off
        self.rows_off = rows_off
        self.row_len  = row_len
        self.num_rows = num_rows
        self.cols     = self._parse_cols(num_cols)

    # ── 底层读写 ──────────────────────────────────────────────────────────────

    def _get_str(self, off: int) -> str:
        toc, str_off = self.toc, self.str_off
        end = toc.index(b"\x00", str_off + off)
        return toc[str_off + off : end].decode("utf-8", "replace")

    @staticmethod
    def _read_int(dtype: int, data: bytes | bytearray, pos: int) -> int:
        fmt = _INT_FMT[dtype]
        sz  = _TYPE_SIZE[dtype]
        return struct.unpack(fmt, data[pos : pos + sz])[0]

    @staticmethod
    def write_int(dtype: int, data: bytearray, pos: int, val: int) -> None:
        """原地写入整数字段（供外部修补调用）。"""
        fmt = _INT_FMT[dtype]
        sz  = _TYPE_SIZE[dtype]
        data[pos : pos + sz] = struct.pack(fmt, val)

    # ── 列定义解析 ────────────────────────────────────────────────────────────

    def _parse_cols(self, num_cols: int) -> list[tuple[str, int, int, object]]:
        cols, pos = [], 32
        for _ in range(num_cols):
            flag    = self.toc[pos]
            name    = self._get_str(struct.unpack(">I", self.toc[pos + 1 : pos + 5])[0])
            pos    += 5
            storage = flag & 0xF0
            dtype   = flag & 0x0F
            const_val = None
            if storage == 0x30:
                sz = _TYPE_SIZE[dtype]
                if dtype in (0, 1, 2, 3, 4, 5, 6, 7):
                    const_val = self._read_int(dtype, self.toc, pos)
                elif dtype == 10:
                    const_val = self._get_str(struct.unpack(">I", self.toc[pos : pos + 4])[0])
                pos += sz
            cols.append((name, storage, dtype, const_val))
        return cols

    # ── 行迭代 ────────────────────────────────────────────────────────────────

    def iter_rows(self):
        """
        逐行迭代 TOC，每行返回:
          dict[name -> (value, toc_byte_pos_or_None, dtype)]
        toc_byte_pos 为 None 表示该字段为常量列（不在行数据中）。
        """
        for r in range(self.num_rows):
            rpos: int = self.rows_off + r * self.row_len
            fields: dict[str, tuple] = {}
            for name, storage, dtype, const_val in self.cols:
                if storage == 0x50:
                    sz = _TYPE_SIZE[dtype]
                    if dtype == 10:
                        val = self._get_str(struct.unpack(">I", self.toc[rpos : rpos + 4])[0])
                    elif dtype in (0, 1, 2, 3, 4, 5, 6, 7):
                        val = self._read_int(dtype, self.toc, rpos)
                    else:
                        val = None
                    fields[name] = (val, rpos, dtype)
                    rpos += sz
                elif storage == 0x30:
                    fields[name] = (const_val, None, dtype)
            yield fields

    # ── _sg.txt 条目提取 ──────────────────────────────────────────────────────

    def sg_entries(self) -> list[tuple]:
        """
        提取所有 _sg.txt 条目，返回列表，每项为：
          (filename, plain_bytes,
           fsize_pos, exsize_pos, foff_pos,
           fsize_dtype, exsize_dtype, foff_dtype)
        """
        result = []
        for fields in self.iter_rows():
            fn = fields.get("FileName", ("", None, 0))[0]
            if not (isinstance(fn, str) and fn.endswith("_sg.txt")):
                continue
            fsize,  fsize_pos,  fsize_dt  = fields.get("FileSize",    (0, None, 4))
            exsize, exsize_pos, exsize_dt = fields.get("ExtractSize", (0, None, 4))
            foff,   foff_pos,   foff_dt   = fields.get("FileOffset",  (0, None, 4))
            if not fsize or fsize_pos is None or exsize_pos is None or foff_pos is None:
                continue
            abs_off = self.toc_idx + foff
            plain   = decomp_crilayla(self.raw[abs_off : abs_off + fsize])
            result.append((
                fn, plain,
                fsize_pos, exsize_pos, foff_pos,
                fsize_dt, exsize_dt, foff_dt,
            ))
        return result


# ──────────────────────────────────────────────────────────────────────────────
# 公共接口
# ──────────────────────────────────────────────────────────────────────────────

def _decode_utf_header(utf: bytes | bytearray) -> tuple[int, int, int, int, list[tuple[str, int, int, object]]]:
    """解析 @UTF 表头与列定义，返回 (rows_off, str_off, row_len, num_rows, cols)。"""
    rows_off, str_off, _, _ = struct.unpack(">IIII", utf[8:24])
    num_cols, row_len, num_rows = struct.unpack(">HHI", utf[24:32])
    rows_off += 8
    str_off  += 8
    cols: list[tuple[str, int, int, object]] = []
    pos = 32
    for _ in range(num_cols):
        flag = utf[pos]
        noff = struct.unpack(">I", utf[pos + 1 : pos + 5])[0]
        end  = utf.index(b"\x00", str_off + noff)
        name = utf[str_off + noff : end].decode("utf-8", "replace")
        pos += 5
        storage = flag & 0xF0
        dtype   = flag & 0x0F
        const_val = None
        if storage == 0x30:
            sz = _TYPE_SIZE[dtype]
            if dtype in _INT_FMT:
                const_val = struct.unpack(_INT_FMT[dtype], utf[pos : pos + sz])[0]
            elif dtype == 10:
                soff = struct.unpack(">I", utf[pos : pos + 4])[0]
                send = utf.index(b"\x00", str_off + soff)
                const_val = utf[str_off + soff : send].decode("utf-8", "replace")
            pos += sz
        cols.append((name, storage, dtype, const_val))
    return rows_off, str_off, row_len, num_rows, cols


def _extract_sg_rows(fn: str, plain: bytes) -> list[tuple[str, str, str]]:
    """从单个 _sg.txt 明文字节中提取含繁体中文的行。"""
    rows = []
    for line in plain.decode("utf-8", "replace").splitlines():
        if "^" not in line:
            continue
        parts = line.split("^")
        if len(parts) >= 3 and is_zh(parts[2]):
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def extract_sg_from_cpk(path: Path) -> dict[str, list[tuple[str, str, str]]]:
    """
    从 CPK 文件提取所有 _sg.txt 中含繁体中文的行。
    优先通过 CPK 文件头按需 seek 读取 TOC 与 _sg.txt，避免整包读盘；
    若文件格式非标准则回退至整包扫描。

    返回: { sg文件名 -> [(行ID, 英文列, 繁中列), ...] }
    若文件无法解析则返回空字典（不抛出异常）。
    """
    result: dict[str, list[tuple[str, str, str]]] = {}
    try:
        with path.open("rb") as f:
            head = f.read(16)
            if len(head) >= 16 and head[:4] == b"CPK ":
                utf_sz = struct.unpack("<Q", head[8:16])[0]
                if 32 <= utf_sz <= 1024 * 1024:
                    utf_raw = f.read(utf_sz)
                    utf = xor_utf(utf_raw) if utf_raw[:4] != b"@UTF" else utf_raw
                    if utf[:4] == b"@UTF":
                        rows_off, _, _, num_rows, cols = _decode_utf_header(utf)
                        toc_off = toc_sz = None
                        if num_rows >= 1:
                            rpos = rows_off
                            for cname, storage, dtype, cval in cols:
                                val = cval
                                if storage == 0x50:
                                    sz = _TYPE_SIZE[dtype]
                                    if dtype in _INT_FMT:
                                        val = struct.unpack(_INT_FMT[dtype], utf[rpos : rpos + sz])[0]
                                    rpos += sz
                                if cname == "TocOffset":
                                    toc_off = val
                                elif cname == "TocSize":
                                    toc_sz = val

                        if not toc_off or not toc_sz:
                            return {}
                        f.seek(toc_off)
                        toc_hdr = f.read(16)
                        if len(toc_hdr) >= 16 and toc_hdr[:4] == b"TOC ":
                            real_toc_sz = struct.unpack("<Q", toc_hdr[8:16])[0]
                            toc_raw = f.read(real_toc_sz)
                            toc = xor_utf(toc_raw) if toc_raw[:4] != b"@UTF" else toc_raw
                            if toc[:4] != b"@UTF" or b"_sg.txt" not in toc:
                                return {}
                            t_rows_off, t_str_off, t_row_len, t_num_rows, t_cols = _decode_utf_header(toc)
                            for r in range(t_num_rows):
                                rp = t_rows_off + r * t_row_len
                                fn, fsize, foff = "", 0, 0
                                for cname, storage, dtype, cval in t_cols:
                                    if storage == 0x50:
                                        sz = _TYPE_SIZE[dtype]
                                        if cname == "FileName" and dtype == 10:
                                            soff = struct.unpack(">I", toc[rp : rp + 4])[0]
                                            send = toc.index(b"\x00", t_str_off + soff)
                                            fn = toc[t_str_off + soff : send].decode("utf-8", "replace")
                                        elif cname == "FileSize" and dtype in _INT_FMT:
                                            fsize = struct.unpack(_INT_FMT[dtype], toc[rp : rp + sz])[0]
                                        elif cname == "FileOffset" and dtype in _INT_FMT:
                                            foff = struct.unpack(_INT_FMT[dtype], toc[rp : rp + sz])[0]
                                        rp += sz
                                    elif storage == 0x30:
                                        if cname == "FileName":
                                            fn = cval
                                        elif cname == "FileSize":
                                            fsize = cval
                                        elif cname == "FileOffset":
                                            foff = cval
                                if isinstance(fn, str) and fn.endswith("_sg.txt") and fsize:
                                    f.seek(toc_off + foff)
                                    plain = decomp_crilayla(f.read(fsize))
                                    rows = _extract_sg_rows(fn, plain)
                                    if rows:
                                        result[fn] = rows
                            return result

        # 非标准 CPK 结构回退到全量扫描
        raw    = path.read_bytes()
        parser = _TocParser(raw)
        for fn, plain, *_ in parser.sg_entries():
            rows = _extract_sg_rows(fn, plain)
            if rows:
                result[fn] = rows
    except Exception:
        pass
    return result


def _cvt_zh(text: str) -> str:
    """保持繁中原文直出（不做繁轉簡）。"""
    return text


def _swap_sg_text(
    raw_txt: bytes,
    ext_id_map: dict[str, str],
    global_en2zh: dict[str, str] | None = None,
) -> tuple[bytes, int, int, int]:
    """
    将繁中文本注入单个 _sg.txt 的字节内容（内部函数）。

    优先级：col2 已是繁中 > 同包同文件行号精确匹配（可选 global_en2zh 仅作向后兼容）。
    返回 (新文本字节, 直接繁中行数, 行号匹配数, 全局词库匹配数)。
    """
    text   = raw_txt.decode("utf-8", "replace")
    zh_ok  = trans_id = trans_global = 0
    out_lines: list[str] = []

    for line in text.splitlines(keepends=True):
        eol  = ""
        if line.endswith("\r\n"):
            body, eol = line[:-2], "\r\n"
        elif line.endswith("\n"):
            body, eol = line[:-1], "\n"
        else:
            body = line

        if "^" not in body:
            out_lines.append(line)
            continue

        parts = body.split("^")
        if len(parts) < 3:
            out_lines.append(line)
            continue

        line_id, col1, col2 = parts[0], parts[1], parts[2]
        if is_zh(col2) or col2.strip() == "？？？":
            parts[1] = _cvt_zh(col2)
            out_lines.append("^".join(parts) + eol)
            zh_ok += 1
        elif line_id in ext_id_map:
            parts[1] = _cvt_zh(ext_id_map[line_id])
            out_lines.append("^".join(parts) + eol)
            trans_id += 1
        elif global_en2zh and col1 in global_en2zh:
            parts[1] = _cvt_zh(global_en2zh[col1])
            out_lines.append("^".join(parts) + eol)
            trans_global += 1
        else:
            out_lines.append(line)

    return "".join(out_lines).encode("utf-8"), zh_ok, trans_id, trans_global


def patch_cpk_sg_text(
    raw: bytes,
    ext_zh: dict[str, dict[str, str]],
    global_en2zh: dict[str, str] | None = None,
) -> tuple[bytes, int, int, int]:
    """
    将繁中文本注入 CPK 中的全部 _sg.txt 条目（原地修补字节流）。

    Args:
        raw          : CPK 原始字节。
        ext_zh       : { sg文件名 -> { 行ID -> 繁中文本 } }（同包行号精确匹配）。
        global_en2zh : { 英文原文 -> 繁中译文 }（全局词库跨包匹配）。

    Returns:
        (新CPK字节, 直接繁中行数, 行号匹配数, 全局词库匹配数)
        若无任何修改则返回原始 raw。
    """
    try:
        parser = _TocParser(raw)
    except Exception:
        return raw, 0, 0, 0

    out_cpk     = bytearray(raw)
    t_zh = t_id = t_glob = 0
    patched_any = False

    for fn, plain, fsize_pos, exsize_pos, foff_pos, fsize_dt, exsize_dt, foff_dt in parser.sg_entries():
        new_plain, zh_ok, tid, tglob = _swap_sg_text(plain, ext_zh.get(fn, {}), global_en2zh)
        t_zh  += zh_ok
        t_id  += tid
        t_glob += tglob
        if zh_ok + tid + tglob == 0:
            continue

        # 16 字节对齐后追加新文本
        pad = (16 - (len(out_cpk) % 16)) % 16
        if pad:
            out_cpk.extend(b"\x00" * pad)
        new_rel_off = len(out_cpk) - parser.toc_idx
        out_cpk.extend(new_plain)

        # 更新 TOC 中该条目的 FileSize / ExtractSize / FileOffset
        _TocParser.write_int(fsize_dt,  parser.toc, fsize_pos,  len(new_plain))
        _TocParser.write_int(exsize_dt, parser.toc, exsize_pos, len(new_plain))
        _TocParser.write_int(foff_dt,   parser.toc, foff_pos,   new_rel_off)
        patched_any = True

    if not patched_any:
        return raw, 0, 0, 0

    # 将修改后的 TOC 写回（若原来是加密的则重新加密）
    new_toc = xor_utf(bytes(parser.toc)) if parser.was_enc else bytes(parser.toc)
    if len(new_toc) != parser.toc_sz:
        # TOC 长度变化说明解析有误，放弃修补
        return raw, 0, 0, 0

    out_cpk[parser.toc_idx + 16 : parser.toc_idx + 16 + parser.toc_sz] = new_toc
    return bytes(out_cpk), t_zh, t_id, t_glob


def _extract_cpk_entries(
    path: Path,
    resolve_key,
    target_keys: set[str],
) -> dict[str, bytes]:
    """按自定义键提取 CPK 内指定条目（自动处理 CRILAYLA 解压）。"""
    if not target_keys:
        return {}
    result: dict[str, bytes] = {}
    try:
        parser = _TocParser(path.read_bytes())
        for fields in parser.iter_rows():
            key = resolve_key(fields)
            if not key or key not in target_keys:
                continue
            fsize = fields.get("FileSize", (0, None, 4))[0]
            foff  = fields.get("FileOffset", (0, None, 4))[0]
            if not fsize or foff is None:
                continue
            abs_off = parser.toc_idx + foff
            result[key] = decomp_crilayla(parser.raw[abs_off : abs_off + fsize])
            if len(result) == len(target_keys):
                break
    except Exception:
        pass
    return result


def extract_files_from_cpk(path: Path, target_names: set[str]) -> dict[str, bytes]:
    """
    从 CPK 文件中提取指定文件名的条目（自动处理 CRILAYLA 解压）。

    Args:
        path         : CPK 文件路径。
        target_names : 需要提取的 FileName 集合。

    Returns:
        { 文件名 -> 解压后的文件字节 }；若无法解析或无命中则返回空字典。
    """
    return _extract_cpk_entries(
        path,
        lambda f: f.get("FileName", ("", None, 0))[0],
        target_names,
    )


def extract_relpaths_from_cpk(path: Path, target_relpaths: set[str]) -> dict[str, bytes]:
    """
    从 CPK 文件中按内部相对路径（DirName/FileName 或 FileName）提取条目。

    Args:
        path            : CPK 文件路径。
        target_relpaths : 需要提取的内部相对路径集合（POSIX 风格）。

    Returns:
        { 相对路径 -> 解压后的文件字节 }；若无法解析或无命中则返回空字典。
    """
    def _rel_key(fields: dict) -> str:
        fn = fields.get("FileName", ("", None, 0))[0]
        dn = fields.get("DirName",  ("", None, 0))[0]
        if not isinstance(fn, str) or not fn:
            return ""
        if isinstance(dn, str) and dn:
            return f"{dn.strip('/')}/{fn}"
        return fn

    return _extract_cpk_entries(path, _rel_key, target_relpaths)


def _encode_utf_table(
    table_name: str,
    cols: list[tuple[str, int, int, object]],
    rows: list[dict[str, object]],
) -> bytes:
    """按 CRI @UTF 規格序列化多行資料表（與官方 CPKMC 完全一致的位元對齊）。"""
    str_buf = bytearray()
    str_off_map: dict[str, int] = {}

    def intern(s: str) -> int:
        if s not in str_off_map:
            str_off_map[s] = len(str_buf)
            str_buf.extend(s.encode("utf-8") + b"\x00")
        return str_off_map[s]

    # CRI CPKMC 固定先寫入 <NULL> 再寫入表名
    intern("<NULL>")
    table_name_off = intern(table_name)
    col_def = bytearray()
    row_len = 0
    for name, storage, dtype, const_val in cols:
        flag = (storage & 0xF0) | (dtype & 0x0F)
        col_def.append(flag)
        col_def.extend(struct.pack(">I", intern(name)))
        if storage == 0x30:
            if dtype in _INT_FMT:
                col_def.extend(struct.pack(_INT_FMT[dtype], int(const_val)))
            elif dtype == 10:
                col_def.extend(struct.pack(">I", intern(str(const_val))))
            else:
                raise ValueError(f"不支援的常量欄類型 dtype={dtype}")
        elif storage == 0x50:
            row_len += _TYPE_SIZE[dtype]
        else:
            raise ValueError(f"不支援的欄位儲存類型 storage={hex(storage)}")

    rows_buf = bytearray()
    for row in rows:
        for name, storage, dtype, _ in cols:
            if storage != 0x50:
                continue
            val = row[name]
            if dtype in _INT_FMT:
                rows_buf.extend(struct.pack(_INT_FMT[dtype], int(val)))
            elif dtype == 10:
                rows_buf.extend(struct.pack(">I", intern(str(val))))
            else:
                raise ValueError(f"不支援的行欄位類型 dtype={dtype}")

    rows_off_rel = 24 + len(col_def)
    str_off_rel = rows_off_rel + len(rows_buf)
    data_end_rel = str_off_rel + len(str_buf)
    pad = (-data_end_rel) & 7
    data_off_rel = data_end_rel + pad
    payload_size = data_off_rel

    out = bytearray()
    out.extend(b"@UTF")
    out.extend(struct.pack(">I", payload_size))
    out.extend(struct.pack(">IIII", rows_off_rel, str_off_rel, data_off_rel, table_name_off))
    out.extend(struct.pack(">HHI", len(cols), row_len, len(rows)))
    out.extend(col_def)
    out.extend(rows_buf)
    out.extend(str_buf)
    out.extend(b"\x00" * pad)
    return bytes(out)


def list_cpk_filenames(path: Path) -> set[str]:
    """回傳 CPK 內所有檔案名稱的小寫集合（不解壓檔案內容）。"""
    parser = _TocParser(path.read_bytes())
    return {
        str(f.get("FileName", ("", None, 0))[0]).lower()
        for f in parser.iter_rows()
        if f.get("FileName", ("", None, 0))[0]
    }


def patch_cpk_add_files(cpk_path: Path, files_to_add: dict[str, bytes]) -> bool:
    """
    向無 ITOC 的排序 CPK 檔案（如 Ver328_banner1.cpk）安全寫入新檔案。
    不搬動既有資料區塊，僅追加新檔於檔尾並重寫 TOC 與 CPK 檔頭；完全冪等。
    """
    if not files_to_add:
        return False

    raw = bytearray(cpk_path.read_bytes())
    if raw[:4] != b"CPK ":
        raise ValueError(f"非 CRI CPK 檔案: {cpk_path}")
    cpk_sz = struct.unpack("<Q", raw[8:16])[0]
    cpk_raw = raw[16 : 16 + cpk_sz]
    cpk_was_enc = cpk_raw[:4] != b"@UTF"
    cpk_utf = bytearray(xor_utf(bytes(cpk_raw)) if cpk_was_enc else cpk_raw)
    if cpk_utf[:4] != b"@UTF":
        raise ValueError("CPK 檔頭 UTF 解析失敗")

    h_rows_off, _, _, h_num_rows, h_cols = _decode_utf_header(cpk_utf)
    if h_num_rows != 1:
        raise ValueError(f"不支援的 CPK 檔頭列數: {h_num_rows}")
    hdr_pos: dict[str, tuple[int, int, int]] = {}
    pos = h_rows_off
    for cname, storage, dtype, cval in h_cols:
        if storage == 0x50:
            val = struct.unpack(_INT_FMT[dtype], cpk_utf[pos : pos + _TYPE_SIZE[dtype]])[0] if dtype in _INT_FMT else None
            hdr_pos[cname] = (val, pos, dtype)
            pos += _TYPE_SIZE[dtype]
        elif storage == 0x30:
            hdr_pos[cname] = (cval, -1, dtype)

    toc = _TocParser(bytes(raw))
    toc_offset = hdr_pos["TocOffset"][0]
    content_offset = hdr_pos["ContentOffset"][0]
    align = max(1, int(hdr_pos.get("Align", (8, -1, 2))[0] or 8))

    existing_by_name: dict[str, dict[str, object]] = {}
    max_id = -1
    for fields in toc.iter_rows():
        row = {k: v[0] for k, v in fields.items()}
        fn = str(row.get("FileName") or "")
        existing_by_name[fn] = row
        if isinstance(row.get("ID"), int):
            max_id = max(max_id, row["ID"])

    # 冪等檢查：若所有目標檔均已存在、位元組一致，且 TOC data_off 與檔尾均合法對齊，則免改寫
    toc_psize, _, _, toc_data_off = struct.unpack(">IIII", toc.toc[4:20])
    toc_valid = (toc_data_off == toc_psize) and (len(raw) % align == 0)
    all_match = toc_valid
    if all_match:
        for fn, payload in files_to_add.items():
            row = existing_by_name.get(fn)
            if not row or int(row.get("FileSize", -1)) != len(payload):
                all_match = False
                break
            abs_off = toc.toc_idx + int(row["FileOffset"])
            if raw[abs_off : abs_off + len(payload)] != payload:
                all_match = False
                break
    if all_match:
        return False

    # 追加新檔案至檔尾（保持所有既有 1,276 筆偏移不變；若目標檔已在原檔尾且與上次相同可覆寫 TOC 即可）
    delta_packed = 0
    delta_extract = 0
    for fn, payload in files_to_add.items():
        old_row = existing_by_name.get(fn)
        if old_row is not None and int(old_row.get("FileSize", -1)) == len(payload):
            old_abs = toc.toc_idx + int(old_row["FileOffset"])
            if raw[old_abs : old_abs + len(payload)] == payload:
                continue
        pad = (-len(raw)) % align
        if pad:
            raw.extend(b"\x00" * pad)
        abs_off = len(raw)
        raw.extend(payload)
        if old_row is not None:
            delta_packed += len(payload) - int(old_row["FileSize"])
            delta_extract += len(payload) - int(old_row["ExtractSize"])
            rec_id = int(old_row["ID"])
            dir_name = str(old_row.get("DirName") or "")
        else:
            delta_packed += len(payload)
            delta_extract += len(payload)
            max_id += 1
            rec_id = max_id
            dir_name = ""
        existing_by_name[fn] = {
            "DirName": dir_name,
            "FileName": fn,
            "FileSize": len(payload),
            "ExtractSize": len(payload),
            "FileOffset": abs_off - toc.toc_idx,
            "ID": rec_id,
            "UserString": "<NULL>",
        }

    eof_pad = (-len(raw)) % align
    if eof_pad:
        raw.extend(b"\x00" * eof_pad)

    new_rows = sorted(
        existing_by_name.values(),
        key=lambda r: (str(r.get("DirName") or "").upper(), str(r.get("FileName") or "").upper()),
    )
    toc_utf = _encode_utf_table("CpkTocInfo", toc.cols, new_rows)
    toc_payload = xor_utf(toc_utf) if toc.was_enc else toc_utf
    new_toc_sz = 16 + len(toc_payload)
    max_toc_space = content_offset - toc_offset
    if new_toc_sz > max_toc_space:
        raise ValueError(f"新 TOC ({new_toc_sz}B) 超出既有保留空間 ({max_toc_space}B)")

    raw[toc_offset : toc_offset + 16] = b"TOC \x00\x00\x00\x00" + struct.pack("<Q", len(toc_payload))
    raw[toc_offset + 16 : toc_offset + new_toc_sz] = toc_payload
    if new_toc_sz < max_toc_space:
        raw[toc_offset + new_toc_sz : content_offset] = b"\x00" * (max_toc_space - new_toc_sz)

    # 更新 CPK 檔頭統計欄位
    updates = {
        "ContentSize": len(raw) - content_offset,
        "TocSize": new_toc_sz,
        "Files": len(new_rows),
        "EnabledPackedSize": int(hdr_pos["EnabledPackedSize"][0]) + delta_packed,
        "EnabledDataSize": int(hdr_pos["EnabledDataSize"][0]) + delta_extract,
    }
    for cname, nval in updates.items():
        if cname in hdr_pos and hdr_pos[cname][1] >= 0:
            _, ppos, dt = hdr_pos[cname]
            _TocParser.write_int(dt, cpk_utf, ppos, nval)

    raw[16 : 16 + cpk_sz] = xor_utf(bytes(cpk_utf)) if cpk_was_enc else cpk_utf
    tmp_cpk = cpk_path.with_suffix(".cpk.tmp")
    tmp_cpk.write_bytes(raw)
    tmp_cpk.replace(cpk_path)
    return True


def decode_png_rgba(raw: bytes) -> tuple[int, int, bytearray]:
    """将标准 8-bit RGBA PNG 解码为 (width, height, rgba_bytes)。"""
    import zlib

    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("非有效 PNG 文件")
    pos = 8
    w = h = 0
    idat_parts: list[bytes] = []
    while pos + 8 <= len(raw):
        clen = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        cdata = raw[pos + 8 : pos + 8 + clen]
        pos += 12 + clen
        if ctype == b"IHDR":
            w, h, bd, ct, comp, flt, inter = struct.unpack(">IIBBBBB", cdata)
            if (bd, ct, comp, flt, inter) != (8, 6, 0, 0, 0):
                raise ValueError(f"不支持的 PNG 格式: {(bd, ct, comp, flt, inter)}")
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break
    scan = zlib.decompress(b"".join(idat_parts))
    stride = w * 4
    rgba = bytearray(h * stride)
    prev = bytes(stride)
    idx = 0
    for y in range(h):
        ftype = scan[idx]
        idx += 1
        row = bytearray(scan[idx : idx + stride])
        idx += stride
        if ftype == 1:
            for x in range(4, stride):
                row[x] = (row[x] + row[x - 4]) & 0xFF
        elif ftype == 2:
            for x in range(stride):
                row[x] = (row[x] + prev[x]) & 0xFF
        elif ftype == 3:
            for x in range(stride):
                a = row[x - 4] if x >= 4 else 0
                row[x] = (row[x] + ((a + prev[x]) >> 1)) & 0xFF
        elif ftype == 4:
            for x in range(stride):
                a = row[x - 4] if x >= 4 else 0
                b = prev[x]
                c = prev[x - 4] if x >= 4 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[x] = (row[x] + pr) & 0xFF
        elif ftype != 0:
            raise ValueError(f"不支持的 PNG 滤镜类型: {ftype}")
        rgba[y * stride : (y + 1) * stride] = row
        prev = row
    return w, h, rgba


def _encode_png_rgba(w: int, h: int, rgba: bytes | bytearray) -> bytes:
    """将 8-bit RGBA 像素编码为标准 PNG 字节。"""
    import zlib

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    stride = w * 4
    raw_scan = bytearray((stride + 1) * h)
    for y in range(h):
        dst = y * (stride + 1)
        src = y * stride
        raw_scan[dst] = 0
        raw_scan[dst + 1 : dst + 1 + stride] = rgba[src : src + stride]
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw_scan), 6))
        + _chunk(b"IEND", b"")
    )


def parse_plist_frame_rect(frame_dict: dict) -> tuple[int, int, int, int]:
    """从 plist 帧信息提取 (x, y, w, h) 整数像素矩形。"""
    nums = [int(v) for v in re.findall(r"-?\d+", str(frame_dict.get("frame", "")))]
    if len(nums) != 4:
        raise ValueError(f"无法解析 plist frame: {frame_dict}")
    return nums[0], nums[1], nums[2], nums[3]


def patch_menu_lang_button_in_cpk(cpk_path: Path) -> bool:
    """将 CPK 内设定页语言按钮切换为「简体中文」贴图（同时对齐 menu_option_en_img.png 与 cn 框）。"""
    import plistlib

    sc_asset = Path(__file__).resolve().parent / "assets" / "menu_option_sc_img.png"
    extracted = extract_files_from_cpk(cpk_path, {"menu.plist", "menu.png"})
    raw_plist = extracted.get("menu.plist")
    raw_png = extracted.get("menu.png")
    if not raw_plist or not raw_png:
        return False

    pl = plistlib.loads(raw_plist)
    frames = pl.get("frames") if isinstance(pl, dict) else None
    if not isinstance(frames, dict):
        return False
    cn_frame = frames.get("menu_option_cn_img.png")
    en_frame = frames.get("menu_option_en_img.png")
    if not cn_frame:
        return False

    to_write: dict[str, bytes] = {}
    if en_frame != cn_frame:
        frames["menu_option_en_img.png"] = dict(cn_frame)
        to_write["menu.plist"] = plistlib.dumps(pl)

    if sc_asset.is_file() and not cn_frame.get("rotated", False):
        fx, fy, fw, fh = parse_plist_frame_rect(cn_frame)
        sw, sh, srgba = decode_png_rgba(sc_asset.read_bytes())
        aw, ah, argba = decode_png_rgba(raw_png)
        if (sw, sh) == (fw, fh) and fx + fw <= aw and fy + fh <= ah:
            changed = False
            for r in range(fh):
                a_off = ((fy + r) * aw + fx) * 4
                s_off = r * fw * 4
                seg = srgba[s_off : s_off + fw * 4]
                if argba[a_off : a_off + fw * 4] != seg:
                    argba[a_off : a_off + fw * 4] = seg
                    changed = True
            if changed:
                to_write["menu.png"] = _encode_png_rgba(aw, ah, argba)

    return patch_cpk_add_files(cpk_path, to_write) if to_write else False
