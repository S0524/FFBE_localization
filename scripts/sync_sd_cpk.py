"""
同步繁体中文 UI 图片、界面 CPK 素材（native/en/sd）以及预解包目录（static/cpk_extract/en）。

1. 按去版本号后的相对路径与基础文件名匹配 native/en/sd -> work/en/sd。
2. 若提供 --en-cpk-extract 与 --out-cpk-extract，则从 zh/sd 对应 CPK 中提取繁中条目
   覆盖 static/cpk_extract/en 下的同名文件（如 area / banner / gacha 解包图）。
"""
import argparse
import json
import re
import shutil
import zipfile
from collections import Counter
from pathlib import Path

from ffbe_cpk import extract_files_from_cpk, patch_cpk_add_files

VER_PAT = re.compile(r"^Ver(\d+)_(.+)$")


def strip_ver(name: str) -> str:
    """去除文件名前缀 Ver123_，提取原始基础文件名。"""
    m = VER_PAT.match(name)
    return m.group(2) if m else name


def index_zh(zh_root: Path):
    """扫描繁中素材目录，分别建立带版本号与无版本号的文件索引。"""
    ver_map:   dict[tuple[Path, str], tuple[int, Path]] = {}
    plain_map: dict[tuple[Path, str], Path]             = {}

    for p in zh_root.rglob("*"):
        if not p.is_file():
            continue
        rel_dir = p.parent.relative_to(zh_root)
        m = VER_PAT.match(p.name)
        ver  = int(m.group(1)) if m else -1
        base = m.group(2) if m else p.name
        if m:
            key = (rel_dir, base)
            if key not in ver_map or ver > ver_map[key][0]:
                ver_map[key] = (ver, p)
        else:
            plain_map[(rel_dir, p.name)] = p

    return ver_map, plain_map


def find_zh_file(rel_dir: Path, filename: str, ver_map: dict, plain_map: dict) -> Path | None:
    """按相对目录与基础文件名查找对应的繁中文件（优先匹配带版本号的高版本条目）。"""
    m = VER_PAT.match(filename)
    base = m.group(2) if m else filename
    if (rel_dir, base) in ver_map:
        return ver_map[(rel_dir, base)][1]
    if (rel_dir, filename) in plain_map:
        return plain_map[(rel_dir, filename)]
    return None


def _png_dim_bytes(hdr: bytes) -> tuple[int, int] | None:
    """从 PNG 字节头提取宽高像素尺寸。"""
    if len(hdr) >= 24 and hdr[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(hdr[16:20], "big"), int.from_bytes(hdr[20:24], "big")
    return None


def _png_dim(p: Path) -> tuple[int, int] | None:
    """读取 PNG 文件头中的宽高尺寸（像素），非 PNG 或读取失败返回 None。"""
    try:
        with p.open("rb") as f:
            return _png_dim_bytes(f.read(24))
    except OSError:
        return None


def _gacha_sibling_dir(rel_dir: Path) -> Path | None:
    """对 static_banner/gacha/main 与 sub 互查兜底目录。"""
    parts = rel_dir.as_posix().split("/")
    if len(parts) == 3 and parts[0] == "static_banner" and parts[1] == "gacha":
        if parts[2] == "main":
            return Path("static_banner/gacha/sub")
        if parts[2] == "sub":
            return Path("static_banner/gacha/main")
    return None


def sync_gacha_community_art(release_dir: Path, out_gacha_dir: Path, zh_root: Path) -> tuple[int, int]:
    """从官方 release 分包扫描 static/gacha_community/art/*.png，匹配 zh/sd 同名同尺寸图片输出到 work/gacha_community。"""
    manifest = release_dir / "latest.json"
    if not manifest.is_file():
        return 0, 0

    zh_by_name: dict[str, Path] = {}
    for p in zh_root.rglob("*.png"):
        if p.is_file():
            zh_by_name.setdefault(strip_ver(p.name).lower(), p)

    data = json.loads(manifest.read_text(encoding="utf-8"))
    art_sources: dict[str, Path] = {}
    for pk in data.get("packs", []):
        if str(pk.get("id", "")).startswith("zh-tw-"):
            continue
        zp = release_dir / str(pk.get("url", "")).rsplit("/", 1)[-1]
        if not zp.is_file():
            continue
        with zipfile.ZipFile(zp, "r") as zf:
            for name in zf.namelist():
                if name.startswith("static/gacha_community/art/") and name.lower().endswith(".png"):
                    art_sources[name] = zp

    replaced = skipped = 0
    dim_cache: dict[Path, tuple[int, int] | None] = {}
    by_zip: dict[Path, list[str]] = {}
    for arc, zp in art_sources.items():
        fname = Path(arc).name.lower()
        if fname in zh_by_name:
            by_zip.setdefault(zp, []).append(arc)
        else:
            skipped += 1

    for zp, arcs in sorted(by_zip.items()):
        with zipfile.ZipFile(zp, "r") as zf:
            for arc in arcs:
                zh_file = zh_by_name[Path(arc).name.lower()]
                with zf.open(arc) as f:
                    en_dim = _png_dim_bytes(f.read(24))
                if zh_file not in dim_cache:
                    dim_cache[zh_file] = _png_dim(zh_file)
                zh_dim = dim_cache[zh_file]
                if en_dim is not None and zh_dim is not None and en_dim != zh_dim:
                    skipped += 1
                    continue
                rel_out = arc[len("static/gacha_community/"):]
                dst = out_gacha_dir / rel_out
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(zh_file, dst)
                replaced += 1

    return replaced, skipped


def sync_cpk_extract(en_extract: Path, out_extract: Path, ver_map: dict, plain_map: dict) -> tuple[int, int]:
    """根据 static/cpk_extract/en 的目录结构，从 zh/sd 对应 CPK 中提取繁中素材。"""
    if not en_extract.is_dir():
        print(f"[跳过] cpk_extract 源目录不存在: {en_extract}")
        return 0, 0

    # 按 CPK 分组：<rel_dir>/<cpk_dir>/<file>
    grouped: dict[tuple[Path, str], list[Path]] = {}
    for p in en_extract.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(en_extract).parts
        if len(rel_parts) < 2:
            continue
        cpk_dir_rel = Path(*rel_parts[:-1])
        grouped.setdefault((cpk_dir_rel.parent, cpk_dir_rel.name), []).append(p)

    extracted = missed = 0
    for (cat_dir, cpk_dir_name), files in sorted(grouped.items()):
        cpk_filename = strip_ver(cpk_dir_name) + ".cpk"
        zh_cpk = find_zh_file(cat_dir, cpk_filename, ver_map, plain_map)
        if zh_cpk is None:
            # 再尝试直接按去掉 Ver 前缀后的文件名查找
            entry = ver_map.get((cat_dir, cpk_filename))
            zh_cpk = entry[1] if entry else plain_map.get((cat_dir, cpk_filename))
        if zh_cpk is None:
            missed += len(files)
            continue

        target_names = {f.name for f in files}
        extracted_map = extract_files_from_cpk(zh_cpk, target_names)
        for f in files:
            data = extracted_map.get(f.name)
            if data is not None:
                dst = out_extract / f.relative_to(en_extract)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                extracted += 1
            else:
                missed += 1

    return extracted, missed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--en-sd",              required=True, help="离线版原版 en/sd 目录")
    ap.add_argument("--zh-sd",              required=True, help="CDN 档案里的 zh/sd 目录")
    ap.add_argument("--out",                required=True, help="输出目录（例如 work/en/sd）")
    ap.add_argument("--en-cpk-extract",     default="",    help="离线版 static/cpk_extract/en 目录")
    ap.add_argument("--out-cpk-extract",    default="",    help="输出 work/cpk_extract/en 目录")
    ap.add_argument("--release-dir",        default="",    help="官方 release 目录（用于补充 gacha_community 繁中横幅）")
    ap.add_argument("--out-gacha-community",default="",    help="输出 work/gacha_community 目录")
    args = ap.parse_args()

    en_root  = Path(args.en_sd)
    zh_root  = Path(args.zh_sd)
    out_root = Path(args.out)

    ver_map, plain_map = index_zh(zh_root)
    copied = missed = skipped_dim = cross_dir_hits = 0
    copied_ext: Counter[str] = Counter()
    missed_ext: Counter[str] = Counter()

    for p in en_root.rglob("*"):
        if not p.is_file():
            continue
        rel_dir = p.parent.relative_to(en_root)
        ext     = p.suffix.lower() or "(无后缀)"
        src     = find_zh_file(rel_dir, p.name, ver_map, plain_map)
        from_sibling = False
        if src is None and p.suffix.lower() == ".png":
            sib = _gacha_sibling_dir(rel_dir)
            if sib is not None:
                src = find_zh_file(sib, p.name, ver_map, plain_map)
                from_sibling = src is not None
        if src and p.suffix.lower() == ".png":
            sd, dd = _png_dim(p), _png_dim(src)
            if sd is not None and dd is not None and sd != dd:
                skipped_dim += 1
                src = None
                from_sibling = False

        if src:
            dst = out_root / rel_dir / p.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
            if from_sibling:
                cross_dir_hits += 1
            copied_ext[ext] += 1
        else:
            missed += 1
            missed_ext[ext] += 1

    cpk_hit   = copied_ext.get(".cpk", 0)
    cpk_total = cpk_hit + missed_ext.get(".cpk", 0)
    png_hit   = copied_ext.get(".png", 0)
    png_total = png_hit + missed_ext.get(".png", 0)

    dim_note = f"（跳过尺寸不符 {skipped_dim} 个）" if skipped_dim else ""
    print(f"完成！成功匹配并生成中文素材: {copied} 个，未匹配保留原版: {missed} 个{dim_note}")
    print(f"  - UI 界面包 (.cpk): 匹配 {cpk_hit} / {cpk_total}")
    print(f"  - 活动/召唤横幅 (.png): 匹配 {png_hit} / {png_total}（含跨子目录 gacha/main<->sub 同尺寸补充 {cross_dir_hits} 个；其余多为离线版独立英文横幅，无繁中档案）")
    print(f"输出目录: {out_root}")

    if args.en_cpk_extract and args.out_cpk_extract:
        ext_ok, ext_miss = sync_cpk_extract(
            Path(args.en_cpk_extract),
            Path(args.out_cpk_extract),
            ver_map,
            plain_map,
        )
        print(f"CPK 预解包图集同步: 提取繁中 {ext_ok:,} 个，未匹配保留原版 {ext_miss:,} 个 -> {args.out_cpk_extract}")

    if args.release_dir and args.out_gacha_community:
        gc_ok, gc_skip = sync_gacha_community_art(
            Path(args.release_dir),
            Path(args.out_gacha_community),
            zh_root,
        )
        print(f"社区卡池插画同步: 替换繁中 {gc_ok} 个，无对应保留 {gc_skip} 个 -> {args.out_gacha_community}")

    custom_banner_dir = Path(__file__).resolve().parent / "custom_banners"
    if custom_banner_dir.is_dir():
        banner_payloads = {p.name: p.read_bytes() for p in sorted(custom_banner_dir.glob("*.png"))}
        if banner_payloads:
            if args.out_cpk_extract:
                ext_bdir = Path(args.out_cpk_extract) / "banner" / "Ver328_banner1"
                if ext_bdir.is_dir():
                    for bname, bdata in banner_payloads.items():
                        (ext_bdir / bname).write_bytes(bdata)
            bcpk = out_root / "banner" / "Ver328_banner1.cpk"
            if not bcpk.is_file() and (en_root / "banner" / "Ver328_banner1.cpk").is_file():
                bcpk.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(en_root / "banner" / "Ver328_banner1.cpk", bcpk)
            if bcpk.is_file():
                chg = patch_cpk_add_files(bcpk, banner_payloads)
                print(f"Ver328_banner1.cpk 補齊 {len(banner_payloads)} 張交換商店橫幅: {'已寫入' if chg else '已存在（略過）'}")


if __name__ == "__main__":
    main()
