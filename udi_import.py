# -*- coding: utf-8 -*-
"""药监局 UDI 发布文件导入器（只导检验试剂子集）

用法（最常用）：
    python udi_import.py                 # 只扫 udi_inbox 目录里的 ZIP
    python udi_import.py --dry-run       # 先看命中多少条，不写库

也可以指定具体文件或目录：
    python udi_import.py D:\\下载\\UDID_MONTH_UPDATE_202610.zip
    python udi_import.py D:\\下载\\UDID_DAY_UPDATE_20261119.zip --all
    python udi_import.py <文件或目录> --limit 1000   # 只导入前 N 条符合条件的产品

发布文件来自 https://udi.nmpa.gov.cn/download.html （每日/每周/每月/全量）。
**月度包是「ZIP 套 ZIP」**：月度 ZIP → 每天一个 ZIP → 里面才是 XML。
导入器会按层解开（最多 4 层），把里面所有 XML 逐个扫，解压后的目录也能直接传。
默认按 IVD_KEYWORDS 过滤，只保留检验试剂类产品，库体积小、查得快。
重复导入同一 DI 会更新产品信息（保留已绑定的试剂关系），个别损坏文件会被跳过并提示。
"""
import argparse
import io
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from app.extensions import db                       # noqa: E402
from app.models.udi import UdiProduct               # noqa: E402
from app.services.udi_service import IVD_EXCLUDE, IVD_KEYWORDS   # noqa: E402

# 旧的 UDI 发布包放这里，运行不带参数时只扫这个目录
INBOX_DIR = BASE_DIR / "udi_inbox"
MAX_ZIP_DEPTH = 4        # 月度包→日包→… 最多解这么深，防止异常包无限递归

# XML 字段（药监局发布文件的拼音缩写字段名）
F_DI = "zxxsdycpbs"
F_CODING = "cpbsbmtxmc"
F_NAME = "cpmctymc"
F_SPEC = "ggxh"
F_MFR = "ylqxzcrbarmc"
F_REG = "zczbhhzbapzbh"
F_CAT = "cplb"

# XML 1.0 不允许的控制字符（个别发布文件里混有裸控制符）
_ILLEGAL_XML = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class _CleanStream:
    """包装二进制流，过滤非法控制字符，避免一个脏字节让整包解析失败。"""

    def __init__(self, raw):
        self._raw = raw

    def read(self, size=-1):
        data = self._raw.read(size)
        if not data:
            return data
        return _ILLEGAL_XML.sub(b" ", data)


def _field(elem, tag: str) -> str:
    return (elem.findtext(tag) or "").strip()


def _clean_reg(value: str) -> str:
    """清洗注册证/备案号：药监局数据里常见 "京大械备20180038号,京大械备20180038" 这类同号重复，
    按去掉尾部"号"的归一值去重，优先保留带"号"的写法。"""
    parts = [p.strip() for p in re.split(r"[,，;；/]", value or "") if p.strip()]
    out, index = [], {}
    for part in parts:
        key = part.rstrip("号").strip().lower()
        if not key:
            continue
        if key in index:
            if part.endswith("号") and not out[index[key]].endswith("号"):
                out[index[key]] = part
            continue
        index[key] = len(out)
        out.append(part)
    return ",".join(out)


def _is_ivd(name: str, reg_no: str, keywords=IVD_KEYWORDS) -> bool:
    if not name:
        return False
    if any(x in name for x in IVD_EXCLUDE):
        return False
    return any(k in name for k in keywords) or "试剂" in (reg_no or "")


def _iter_zip_streams(zf, prefix: str = "", depth: int = 0):
    """在已打开的 ZIP 里逐层找 XML：同一层是 XML 就直接产出，是 ZIP 就解下去。

    月度包结构是 月度.zip → 20261101.zip / 20261102.zip … → *.xml，
    所以必须递归解，不能只看最外层的 namelist()。
    """
    for name in sorted(zf.namelist()):
        if name.endswith("/"):
            continue                      # 目录条目
        low = name.lower()
        if low.endswith(".xml"):
            with zf.open(name) as stream:
                yield stream, prefix + Path(name).name
        elif low.endswith(".zip") and depth < MAX_ZIP_DEPTH:
            data = zf.read(name)          # 内层 ZIP 一般几 MB，整段读进内存更稳
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as inner:
                    yield from _iter_zip_streams(
                        inner, prefix + Path(name).stem + "/", depth + 1)
            except zipfile.BadZipFile as exc:
                print(f"[UDI] 内层压缩包损坏，跳过：{prefix}{name}（{exc}）")


def _iter_sources(path: Path, zips_only: bool = False):
    """逐个产出 (二进制流, 来源名)。

    - 目录：挑出其中的 .zip（zips_only=True 时严格只认 .zip，udi_inbox 用这个）
    - ZIP：按层解开，产出里面所有 XML（支持 ZIP 套 ZIP 的月度包）
    - 单个 XML：直接读
    """
    if path.is_dir():
        want = (".zip",) if zips_only else (".zip", ".xml")
        files = sorted(p for p in path.iterdir()
                       if p.is_file() and p.suffix.lower() in want)
        if not files:
            print(f"[UDI] {path} 里没有 ZIP 文件，先把这个月的 UDI 包放进去再运行")
        for item in files:
            yield from _iter_sources(item)
        return
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            found = False
            for stream, origin in _iter_zip_streams(zf):
                found = True
                yield stream, f"{path.name}/{origin}"
            if not found:
                raise SystemExit(f"ZIP 里没有 XML（也没有内层 ZIP）：{path.name}")
        return
    with open(path, "rb") as stream:
        yield stream, path.name


def import_package(path, only_ivd: bool = True, dry_run: bool = False,
                   limit: int = 0, source: str = "", force_di=None,
                   zips_only: bool = False) -> dict:
    path = Path(path)
    if not path.exists():
        raise SystemExit(f"文件不存在：{path}")

    force_di = {str(d).strip() for d in (force_di or []) if str(d).strip()}
    found_forced = set()
    stats = {"scanned": 0, "matched": 0, "written": 0, "no_di": 0,
             "updated": 0, "created": 0, "files": 0, "skipped": 0, "forced": 0}
    seen = set()
    pending = 0
    stop = False
    for stream, origin in _iter_sources(path, zips_only=zips_only):
        stats["files"] += 1
        src_tag = (source or origin)[:80]
        try:
            # 用 start 事件抓根元素，便于定期释放内存（全量 XML 可能上 GB）
            context = ET.iterparse(_CleanStream(stream), events=("start", "end"))
            root = None
            for event, elem in context:
                if root is None and event == "start":
                    root = elem
                if event != "end" or elem.tag != "device":
                    continue
                stats["scanned"] += 1
                di = _field(elem, F_DI)
                name = _field(elem, F_NAME)
                reg = _clean_reg(_field(elem, F_REG))
                forced = bool(di) and di in force_di
                if (not di) or (only_ivd and not forced and not _is_ivd(name, reg)):
                    if not di:
                        stats["no_di"] += 1
                    elem.clear()
                    if root is not None and stats["scanned"] % 5000 == 0:
                        root.clear()
                    if limit and stats["matched"] >= limit:
                        stop = True
                        break
                    continue

                if forced:
                    stats["forced"] += 1
                    found_forced.add(di)

                stats["matched"] += 1
                if not dry_run and di not in seen:
                    seen.add(di)
                    obj = UdiProduct(
                        di=di, coding=_field(elem, F_CODING), name=name[:200],
                        spec=_field(elem, F_SPEC)[:255],
                        mfr=_field(elem, F_MFR)[:200], reg_no=reg[:200],
                        cat=_field(elem, F_CAT)[:20], source=src_tag)
                    existed = db.session.get(UdiProduct, di) is not None
                    if existed:
                        # 更新产品信息，保留已绑定的 reagent_id
                        db.session.merge(obj)
                        stats["updated"] += 1
                    else:
                        db.session.add(obj)
                        stats["created"] += 1
                    stats["written"] += 1
                    pending += 1
                    if pending >= 300:
                        db.session.commit()
                        pending = 0

                elem.clear()
                if root is not None and stats["scanned"] % 5000 == 0:
                    root.clear()
                if limit and stats["matched"] >= limit:
                    stop = True
                    break
                # 定向补录：指定的 DI 全找到了就收工，不用把整个全量包扫完
                if force_di and found_forced >= force_di:
                    stop = True
                    break
        except ET.ParseError as exc:
            stats["skipped"] += 1
            print(f"[UDI] 跳过解析失败的文件：{origin}（{exc}）")
        except OSError as exc:
            stats["skipped"] += 1
            print(f"[UDI] 读取失败，跳过：{origin}（{exc}）")

        if not dry_run and pending:
            db.session.commit()
            pending = 0
        if stop:
            break

    return stats


def _ensure_inbox() -> Path:
    """确保 UDI 导入包目录存在，并在里面放一页说明。"""
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    note = INBOX_DIR / "把UDI导入包放这里.txt"
    if not note.exists():
        note.write_text(
            "把药监局下载的 UDI 发布包（.zip）直接放到本文件夹，然后运行：\n"
            "\n"
            "    python udi_import.py\n"
            "\n"
            "导入程序只扫本文件夹里的 .zip，不会去动下载目录或别的地方。\n"
            "月度包是 ZIP 套 ZIP（月度包 → 每天一个包 → XML），程序会自己逐层解开，\n"
            "不用手动解压。重复导入同一个包不会产生重复数据，只会更新产品信息。\n"
            "先看命中多少条不写库：python udi_import.py --dry-run\n",
            encoding="utf-8")
    return INBOX_DIR


def main() -> None:
    parser = argparse.ArgumentParser(
        description="导入药监局 UDI 发布文件（不带参数=只扫 udi_inbox 目录里的 ZIP）")
    parser.add_argument("file", nargs="?", default=None,
                        help=f"ZIP / XML / 目录；不填则默认扫 {INBOX_DIR}")
    parser.add_argument("--all", action="store_true",
                        help="不过滤，导入全部产品（耗材/设备也导入）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写库")
    parser.add_argument("--limit", type=int, default=0, help="最多导入 N 条")
    parser.add_argument("--source", default="", help="来源备注（默认用文件名）")
    parser.add_argument("--di", default="",
                        help="定向补录：指定 DI（逗号分隔），不管名称关键词一律入库；找齐即停止扫描")
    args = parser.parse_args()

    target = Path(args.file) if args.file else _ensure_inbox()
    if args.file is None:
        count = len([p for p in target.iterdir()
                     if p.is_file() and p.suffix.lower() == ".zip"])
        print(f"[UDI] 导入包目录：{target}（找到 {count} 个 ZIP）")
        if count == 0:
            print("[UDI] 目录里还没有 ZIP，把 UDI 发布包放进去再运行即可")
            return

    force = {d.strip() for d in args.di.replace("，", ",").split(",") if d.strip()}
    from app import create_app
    app = create_app()
    with app.app_context():
        if not args.dry_run:
            before = UdiProduct.query.count()
            print(f"[UDI] 导入前已有 {before} 条")
        stats = import_package(target, only_ivd=not args.all,
                               dry_run=args.dry_run, limit=args.limit,
                               source=args.source, force_di=force,
                               zips_only=args.file is None)
        print(f"[UDI] 扫描 {stats['scanned']} 条（{stats['files']} 个文件），"
              f"命中检验试剂 {stats['matched']} 条")
        if stats["forced"]:
            print(f"[UDI] 其中按 --di 强制补录 {stats['forced']} 条")
        if stats["skipped"]:
            print(f"[UDI] 跳过 {stats['skipped']} 个无法解析的文件（其余文件已正常导入）")
        if args.dry_run:
            print("[UDI] 试运行，未写入数据库")
        else:
            print(f"[UDI] 写入 {stats['written']} 条（新增 {stats['created']}，"
                  f"更新 {stats['updated']}），累计 "
                  f"{UdiProduct.query.count()} 条")


if __name__ == "__main__":
    main()
