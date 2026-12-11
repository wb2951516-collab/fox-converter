# -*- coding: utf-8 -*-
"""存量数据修复（v2.3.6 起在后台一次性执行）：重复导入遗留的"孤儿目录"、存档内的
重复邮件、被覆盖的 manifest.json。

背景：v2.3.5 及之前的导入在"同路径存档重复导入"时，先把附件目录按新目录算好并
创建，之后才发现该存档已登记、只把输出目录换回旧目录——附件目录没跟着换，于是新
邮件的附件和内嵌图全写进一个没登记的目录。界面只认登记目录，这些文件就成了
404 / 破图；同一流程还把 manifest.json 覆盖成只剩最后一次导入的条目。

修复原则：只移动、不删除、不覆盖；每个文件的去向都写进报告；拿不准的目录不碰。
三步都是幂等的，中途失败下次启动会重做（全部完成后才打标记）。
"""
import hashlib
import json
import os
import re
import shutil
import time
from collections import defaultdict
from pathlib import Path

from .exporter import msg_hash, write_manifest
from .fox_parser import count_emails
from .store import is_dedup_key

# schema_meta 键：值等于 REPAIR_DONE 表示存量修复已完成（全新空库在启动时直接打上）。
# 修复逻辑有实质变化时改 REPAIR_DONE，已修过的库会再对一遍（幂等，只会补上新的缺口）
REPAIR_STAMP = 'repair_v236'
REPAIR_DONE = '2'
# 无主文件与多余副本的去处（导出根目录下；确认不需要后整个文件夹可直接删除）
HOLD_DIR_NAME = '_孤儿文件_待确认'
HOLD_README = """这个文件夹里的文件，是 Fox Converter 旧版本在"重复导入同一个存档"时留下的：

- 没能对应到任何邮件的附件（邮件已被删除，或所在的存档已删除）
- 登记目录里已经有了的多余副本
- 同一存档内重复邮件的文件（在「重复邮件」子文件夹里）

它们不参与软件的任何功能，放在这里只是为了让你确认后再删。
确认不需要后，把整个文件夹删掉即可。
每个文件原来在哪里，见数据目录 logs 下的 repair-report-*.json。
"""


def _mail_rows(conn):
    """修复需要的邮件登记信息（不含正文）"""
    return conn.execute(
        'SELECT id, archive_id, message_id, source_offset, raw_size, md_file, attachment_files '
        'FROM emails').fetchall()


def _mail_files(row) -> list:
    """一封邮件登记的全部相对路径：Markdown、纯文本、附件与内嵌图"""
    md = row['md_file'] or ''
    files = [md, f'plaintext/{Path(md).name[:-3]}.txt'] if md else []
    return files + json.loads(row['attachment_files'] or '[]')


def _same_file(a: Path, b: Path) -> bool:
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
    except OSError:
        return False
    ha, hb = hashlib.sha1(), hashlib.sha1()
    with open(a, 'rb') as fa, open(b, 'rb') as fb:
        while True:
            ba, bb = fa.read(1 << 20), fb.read(1 << 20)
            if ba != bb:
                return False
            if not ba:
                return True


def _name_key(name: str) -> str:
    """比对文件名用的键：去掉结尾的点和空格。

    Windows 上文件名不能以点结尾（建文件时会悄悄去掉）。旧版本把超长文件名截到 60 个
    字符、只剩一个结尾的点时，数据库登记的是"xxx."，磁盘上却是"xxx"——不忽略这个点，
    这种文件就对不上号。"""
    return name.rstrip('. ')


def _move(src: Path, dst: Path) -> Path:
    """移动文件（同卷为原子改名）；目标已存在时绝不覆盖，另起带序号的文件名"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    final, n = dst, 1
    while final.exists():
        final = dst.with_name(f'{dst.stem}_{n}{dst.suffix}')
        n += 1
    try:
        os.replace(str(src), str(final))
    except OSError:
        shutil.move(str(src), str(final))   # 跨卷：复制 + 删除
    return final


def _remove_empty_tree(d: Path) -> bool:
    """自底向上删掉空目录；目录里还有文件时原样保留并返回 False"""
    removed = True
    for sub in sorted(d.rglob('*'), key=lambda p: len(p.parts), reverse=True):
        if sub.is_dir():
            try:
                sub.rmdir()
            except OSError:
                pass
    try:
        d.rmdir()
    except OSError:
        removed = False
    return removed


def dedupe_step(conn, archives, hold_dir: Path, dry_run: bool = False) -> dict:
    """同一存档内 Message-ID 相同的邮件只保留最早入库的一封。

    多出来那几封的登记文件移到待确认文件夹；与保留的那封登记了同一个路径的文件是
    共用的（重复导入时文件写进了不同目录，登记的相对路径却相同），不能动。
    返回 remove_ids，由调用方从库里删除（全文索引由触发器同步）。"""
    rows = _mail_rows(conn)
    base_of = {a['id']: a.get('export_dir') for a in archives}
    groups = defaultdict(list)
    for r in rows:
        if is_dedup_key(r['message_id']):
            groups[(r['archive_id'], r['message_id'])].append(r)
    extras = []
    for v in groups.values():
        if len(v) > 1:
            v.sort(key=lambda r: r['id'])
            extras.extend(v[1:])
    removed = {r['id'] for r in extras}
    # 保留的邮件仍在引用的（目录, 相对路径）
    dup_arcs = {r['archive_id'] for r in extras}
    kept_refs = set()
    for r in rows:
        base = base_of.get(r['archive_id'])
        if r['id'] in removed or not base or r['archive_id'] not in dup_arcs:
            continue
        for rel in _mail_files(r):
            kept_refs.add((base, rel))

    moves, shared, elsewhere, seen = [], 0, 0, set()
    for r in extras:
        base = base_of.get(r['archive_id'])
        if not base:
            continue
        for rel in _mail_files(r):
            key = (base, rel)
            if key in kept_refs or key in seen:
                shared += 1
                continue
            seen.add(key)
            src = Path(base) / rel
            if not src.is_file():
                elsewhere += 1     # 文件本来就不在登记目录（多半在孤儿目录，由归并一步处理）
                continue
            dst = hold_dir / '重复邮件' / Path(base).name / rel
            moves.append((str(src), str(dst)))
            if not dry_run:
                _move(src, dst)
    return {
        'groups': sum(1 for v in groups.values() if len(v) > 1),
        'remove_ids': sorted(removed),
        'files_moved': len(moves),
        'files_shared_with_kept': shared,
        'files_not_in_registered_dir': elsewhere,
        'moves': moves,
    }


def merge_step(conn, archives, export_root: Path, hold_dir: Path,
               dry_run: bool = False, exclude_ids=()) -> dict:
    """把孤儿目录里的文件归并回登记目录。

    只归并"某封现存邮件登记了这个文件、而登记目录里恰好没有它"的文件——这正是
    404 / 破图的来源。其余（找不到对应邮件的、登记目录里已经有了的）一律移到待确认
    文件夹。登记目录里已有同名文件时绝不覆盖。

    只处理能确认是本程序建的目录：名字是某个已登记存档的文件名加序号（net_1_2），
    且里面有 attachments 子目录（或者是空目录）。其它目录不碰。

    最后把待确认文件夹里的文件再对一遍：上一轮整理时因为文件名对不上而被当成无主的
    （见 _name_key），现在能对上就归并回去；对不上的留在原处。

    exclude_ids：这一轮将被删除的重复邮件（dry_run 时库还没删，要在这里排除）。"""
    export_root, hold_dir = Path(export_root), Path(hold_dir)
    reg = {str(Path(a['export_dir']).resolve()).lower()
           for a in archives if a.get('export_dir')}
    base_of = {a['id']: a.get('export_dir') for a in archives}
    stem_res = [re.compile(re.escape(Path(a['source_path']).stem) + r'_(\d+)$')
                for a in archives if a.get('source_path')]
    result = {'merged': 0, 'held': 0, 'redundant': 0, 'stale_copies': 0, 'unowned': 0,
              'bytes_merged': 0, 'bytes_held': 0, 'mails_fixed': [], 'moves': [], 'held_moves': [],
              'restored_from_hold': [], 'removed_dirs': [], 'left_dirs': [], 'untouched': []}
    if not export_root.is_dir():
        return result

    # 附件目录名 → 登记了该目录的邮件 [(id, 存档 id, {登记的文件名（规范化后）})]
    by_hash = defaultdict(list)
    for r in _mail_rows(conn):
        if r['id'] in exclude_ids:
            continue
        names = set()
        for rel in json.loads(r['attachment_files'] or '[]'):
            parts = Path(rel).parts          # ('attachments', <hash>, <文件名>)
            if len(parts) == 3 and _name_key(parts[2]):
                names.add(_name_key(parts[2]))
        by_hash[msg_hash(r['message_id'], r['source_offset'], r['raw_size'])].append(
            (r['id'], r['archive_id'], names))

    # dry_run 时不真的搬文件：把"将要归并到某目标路径的源文件"记下来，
    # 之后遇到同一个目标的其它拷贝时，才能像真跑一样判成"登记目录里已经有了"
    virtual = {}

    def classify(f: Path, h: str):
        """这个附件文件该不该归并：返回 (目标路径, 邮件 id) 或 (None, None)，
        外加登记目录里已有的那一份（真跑时是磁盘上的文件，dry_run 时是即将归并过去的源文件）"""
        key, existing = _name_key(f.name), None
        if not key:
            return None, None, None
        for mid, aid, names in by_hash.get(h, []):
            base = base_of.get(aid)
            if key not in names or not base:
                continue
            t = Path(base) / 'attachments' / h / f.name
            if t.exists() or str(t) in virtual:
                existing = existing or (virtual.get(str(t)) or t)
            else:
                return t, mid, None
        return None, None, existing

    def take(f: Path, h: str, fallback_dst: Path):
        """孤儿目录里的文件：该归并的归并，其余移到待确认"""
        nonlocal n_merged, n_redundant, n_stale, n_unowned, bytes_merged, bytes_held
        target, mid, existing = classify(f, h)
        size = f.stat().st_size
        if target is not None:
            n_merged += 1
            bytes_merged += size
            mails_fixed.add(mid)
            moves.append((str(f), str(target)))
            if dry_run:
                virtual[str(target)] = f
            else:
                _move(f, target)
            return
        if existing is None:
            n_unowned += 1
        elif _same_file(f, existing):
            n_redundant += 1
        else:
            n_stale += 1
        held.append((str(f), str(fallback_dst)))
        bytes_held += size
        if not dry_run:
            _move(f, fallback_dst)

    moves, held = result['moves'], result['held_moves']
    mails_fixed = set()
    n_merged = n_redundant = n_stale = n_unowned = 0
    bytes_merged = bytes_held = 0
    removed_dirs, left_dirs, untouched = (result['removed_dirs'], result['left_dirs'],
                                          result['untouched'])
    for d in sorted(export_root.iterdir()):
        if (not d.is_dir() or d.name == HOLD_DIR_NAME
                or str(d.resolve()).lower() in reg):
            continue
        seq = None
        for rx in stem_res:
            m = rx.match(d.name)
            if m:
                seq = int(m.group(1))
                break
        if seq is None or seq < 2:
            continue
        att = d / 'attachments'
        if not att.is_dir():
            if not any(d.iterdir()):
                if not dry_run:
                    _remove_empty_tree(d)
                (removed_dirs if not d.exists() else left_dirs).append(d.name)
            else:
                untouched.append(d.name)     # 名字像、内容却不是本程序的结构：不动
            continue
        classified = set()
        for hdir in sorted(att.iterdir()):
            if not hdir.is_dir():
                continue
            for f in sorted(hdir.iterdir()):
                if not f.is_file():
                    continue
                classified.add(f)
                take(f, hdir.name, hold_dir / d.name / f.relative_to(d))
        # 其余零散文件（不在 attachments 下的、直接放在 attachments 下的）。dry_run 时上面
        # 分过类的文件还留在原地，不能再当成零散文件数一遍
        for p in sorted(d.rglob('*')):
            if p.is_file() and p not in classified:
                dst = hold_dir / d.name / p.relative_to(d)
                held.append((str(p), str(dst)))
                bytes_held += p.stat().st_size
                if not dry_run:
                    _move(p, dst)
        if not dry_run:
            _remove_empty_tree(d)
        (removed_dirs if not d.exists() else left_dirs).append(d.name)

    # 待确认文件夹里再对一遍：只捞回现存邮件需要的文件，其余不动
    if hold_dir.is_dir():
        for att in sorted(hold_dir.glob('*/attachments')):
            if not att.is_dir():
                continue
            for hdir in sorted(att.iterdir()):
                if not hdir.is_dir():
                    continue
                for f in sorted(hdir.iterdir()):
                    if not f.is_file():
                        continue
                    target, mid, _ = classify(f, hdir.name)
                    if target is None:
                        continue
                    n_merged += 1
                    mails_fixed.add(mid)
                    moves.append((str(f), str(target)))
                    result['restored_from_hold'].append(str(f))
                    if dry_run:
                        virtual[str(target)] = f
                    else:
                        _move(f, target)
            if not dry_run:
                _remove_empty_tree(att.parent)
    result.update(merged=n_merged, held=len(held), redundant=n_redundant, stale_copies=n_stale,
                  unowned=n_unowned, bytes_merged=bytes_merged, bytes_held=bytes_held,
                  mails_fixed=sorted(mails_fixed))
    return result


def manifest_step(store, archives, dry_run: bool = False) -> dict:
    """按库里的登记信息重建每个存档的 manifest.json（重复导入后它只剩最后一次的条目）"""
    out = []
    for a in archives:
        export_dir = a.get('export_dir')
        if not export_dir or not Path(export_dir).is_dir():
            continue
        entries = store.manifest_entries(a['id'])
        total = len(entries)
        src = a.get('source_path')
        # total_emails 指存档文件里的邮件数；老库存的是"最后一次导入数"，源文件还在就重数一遍
        if src and Path(src).is_file() and Path(src).stat().st_size > 0:
            try:
                total = count_emails(src)
            except (OSError, ValueError):
                pass
        path = Path(export_dir) / 'manifest.json'
        if not dry_run:
            write_manifest(path, entries, a.get('source_name') or '', total)
        out.append({'archive_id': a['id'], 'path': str(path),
                    'exported': len(entries), 'total_emails': total})
    return {'rebuilt': out}


def run_repair(store, export_root: Path, report_dir: Path, log=print,
               dry_run: bool = False) -> dict:
    """执行全部修复，返回给界面提示用的摘要；完整报告写到 report_dir 下的 JSON
    （中途失败也写：已经移动过的文件必须查得到去向）"""
    export_root, report_dir = Path(export_root), Path(report_dir)
    hold_dir = export_root / HOLD_DIR_NAME
    conn = store._conn()
    report = {'started': time.strftime('%Y-%m-%d %H:%M:%S'),
              'dry_run': dry_run, 'export_root': str(export_root),
              'hold_dir': str(hold_dir), 'steps': {}}
    summary = {}
    try:
        archives = store.list_archives()
        t0 = time.time()
        d = report['steps']['dedupe'] = dedupe_step(conn, archives, hold_dir, dry_run)
        if d['remove_ids'] and not dry_run:
            store.delete_mails(d['remove_ids'])
        summary['dedupe_removed'] = len(d['remove_ids'])
        log(f'存量修复·存档内重复邮件：{d["groups"]} 组，移除 {len(d["remove_ids"])} 封，'
            f'移走文件 {d["files_moved"]} 个，用时 {time.time() - t0:.1f} 秒')

        t0 = time.time()
        archives = store.list_archives()
        m = report['steps']['merge'] = merge_step(conn, archives, export_root, hold_dir, dry_run,
                                                  exclude_ids=d['remove_ids'])
        summary.update(merged=m['merged'], held=m['held'], mails_fixed=len(m['mails_fixed']))
        log(f'存量修复·孤儿目录：归并 {m["merged"]} 个文件（修好 {len(m["mails_fixed"])} 封邮件；'
            f'其中从待确认文件夹捞回 {len(m["restored_from_hold"])} 个），'
            f'移入待确认 {m["held"]} 个（无主 {m["unowned"]}、多余副本 {m["redundant"]}、'
            f'内容不同的旧副本 {m["stale_copies"]}），移除空目录 {len(m["removed_dirs"])} 个，'
            f'用时 {time.time() - t0:.1f} 秒')

        t0 = time.time()
        report['steps']['manifest'] = manifest_step(store, archives, dry_run)
        log(f'存量修复·重建清单 {len(report["steps"]["manifest"]["rebuilt"])} 个，'
            f'用时 {time.time() - t0:.1f} 秒')
    except Exception as e:
        report['error'] = f'{type(e).__name__}: {e}'
        raise
    finally:
        report['finished'] = time.strftime('%Y-%m-%d %H:%M:%S')
        report_dir.mkdir(parents=True, exist_ok=True)
        path = report_dir / f'repair-report-{time.strftime("%Y%m%d-%H%M%S")}.json'
        try:
            path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
            summary['report'] = str(path)
        except OSError as e:
            log(f'存量修复：报告写入失败 {type(e).__name__}: {e}')
        if (report['steps'].get('merge', {}).get('held') or
                report['steps'].get('dedupe', {}).get('files_moved')):
            if not dry_run:
                try:
                    hold_dir.mkdir(parents=True, exist_ok=True)
                    (hold_dir / '说明.txt').write_text(HOLD_README, encoding='utf-8')
                except OSError:
                    pass
    return summary
