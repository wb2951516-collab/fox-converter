# -*- coding: utf-8 -*-
"""FastAPI 服务：文件选择 / 解析进度 / 邮件列表搜索 / 附件下载 / 设置"""
import asyncio
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
import zipfile
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Body, Request
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from ..core import FoxArchive, count_emails, is_fox_file, parse_mail, export_mail
from ..core.exporter import write_manifest, _safe_filename
from ..core.repair import run_repair, REPAIR_STAMP, REPAIR_DONE
from ..core.store import Store, SearchTimeout, SEARCH_PROBE_SAMPLE, is_dedup_key
from ..config import (load_config, save_config, get_export_dir, get_data_dir,
                      get_db_path)

# ── 全局状态 ──
app = FastAPI(title='Fox Converter')
_tasks = {}  # task_id -> {status, progress, total, current_subject, error, source}
_store = Store(get_db_path(load_config()))

# 老库升级：后台建覆盖索引（统计聚合 / 头字段搜索）+ 回填分组键 + 重建搜索索引；
# 完成前统计走慢扫描、搜索退回逐行 LIKE（慢，但结果完整），功能均不受影响。
# rebuilt_search：本次后台任务是否重建了搜索索引；reason：触发原因（upgrade 升级 / probe
# 自检发现不完整）；probe_bad：最近一次自检核对不上的封数（供升级路径回归测试与排障）；
# repair：存量修复的摘要（phase=repair 期间界面据此换提示语）
_migration = {'status': 'idle', 'phase': '', 'done': 0, 'total': 0, 'error': '',
              'rebuilt_search': False, 'reason': '', 'probe_bad': 0, 'repair': None}

# "导出目录可以动"的信号：平时置位；后台存量修复整理导出目录期间清除，此时导入、删除存档、
# 迁移都要等它恢复，避免两边同时动同一批文件
_export_dir_ready = threading.Event()
_export_dir_ready.set()


def _wait_file_repair(timeout: float = 900.0):
    _export_dir_ready.wait(timeout)

# 启动后延迟多少秒做搜索索引抽样自检：避开界面首批请求的磁盘争用；≤0 表示关闭（测试用）
SELF_CHECK_DELAY = float(os.environ.get('FOX2MD_SELF_CHECK_DELAY', 8))
# 界面出来多少秒后在后台预热搜索要用的结构；≤0 表示关闭（测试用）
WARM_UP_DELAY = float(os.environ.get('FOX2MD_WARM_UP_DELAY', 2))


def _search_rebuild(reason: str, recheck=None) -> list:
    """后台重建搜索索引：清空 → 回填分组键 → 分块重建两个索引 → 导出词项表、挂触发器、
    打重建标记 → 抽样核对。核对不上就整个重来一次，再只核对上次不过的那几封（recheck
    给的就是必须复查的邮件 id）。通过后清掉 v2.3.x 的旧全文索引。
    返回最后仍核对不上的邮件 id（空表 = 全部通过）"""
    total = _store.email_count()
    _migration.update(status='running', phase='prepare', done=0, total=total,
                      rebuilt_search=True, reason=reason)
    t0 = time.time()
    for attempt in (1, 2):
        _store.search_build_begin()
        # 1) 分组键回填（快，秒级；分组接口在分组键就绪前退回扫表）
        while True:
            n = _store.backfill_norm_keys()
            _migration['done'] += n
            if n == 0:
                break
        # 2) 两个索引分块重建（慢，分块提交，可中断续跑）
        _migration.update(phase='search', done=0, total=total)
        while True:
            done, top = _store.search_build_chunk()
            _migration['done'] = top
            if done:
                break
        _store.search_build_finish()
        bad = _store.search_probe(ids=recheck)
        if not bad:
            recheck = []
            break
        print(f'搜索索引重建后抽样核对：{len(bad)} 封与内容不一致'
              + ('，整个重建重来一次' if attempt == 1 else ''))
        recheck = bad
    _store.search_retire_legacy()
    _migration.update(done=total)
    print(f'搜索索引重建完成（{reason}）：{total} 封，用时 {time.time() - t0:.0f} 秒')
    return recheck


def _migration_worker():
    try:
        # 0) 覆盖索引：老库缺一个或两个（或头字段索引定义过旧）。同步建会拖过 launcher 的
        #    20 秒启动监督，故放这里；各是一条原子 DDL，期间读不受影响
        for missing, build in ((_store.has_stats_index, _store.build_stats_index),
                               (_store.has_header_index, _store.build_header_index)):
            if not missing():
                _migration.update(status='running', phase='index',
                                  done=0, total=_store.email_count())
                build()
        # 1) 搜索索引：就绪且带重建标记 → 不动；否则后台重建一次。v2.3.x 的旧全文索引曾
        #    发现按词漏结果且原因未能定位，不沿用；search_build_finish 打上标记后此后不再重建
        if not (_store.search_ready() and _store.search_stamped()) and _store.email_count() > 0:
            still = _search_rebuild('upgrade')
            if still:
                # 重建两遍仍核对不上：不是重建能解决的问题，记入跳过名单，避免每次启动重来
                _store.probe_skip_add(still)
                print(f'搜索索引：重建后仍有 {len(still)} 封核对不上，已记入跳过名单：{still[:20]}')
        elif _store.has_legacy_fts():
            # 上次升级在"重建完成"与"清旧索引"之间中断，或装回过旧版本：新索引现成可用，直接清
            _store.search_retire_legacy()
        # 2) 存量修复：v2.3.5 及之前重复导入遗留的孤儿目录（附件 404 / 破图）、存档内的
        #    重复邮件、被覆盖的 manifest.json。只移动不删除，去向写进数据目录 logs 下的报告；
        #    全部做完才打标记，中途失败下次启动重做
        if _store.meta_get(REPAIR_STAMP) != REPAIR_DONE:
            _export_dir_ready.clear()
            try:
                _migration.update(status='running', phase='repair', done=0, total=0)
                cfg = load_config()
                summary = run_repair(_store, get_export_dir(cfg), get_data_dir(cfg) / 'logs')
                with _store.transaction():
                    _store.meta_set(REPAIR_STAMP, REPAIR_DONE)
                summary['finished_at'] = time.time()   # 界面据此判断要不要补一次结果提示
                _migration['repair'] = summary
            finally:
                _export_dir_ready.set()
        _migration.update(status='done')
    except Exception as e:
        traceback.print_exc()  # 后台线程没有调用方，栈只能靠 stderr（冻结后即 app.log）留下
        _migration.update(status='error', error=str(e))


def _search_self_check():
    """搜索索引抽样自检：随机抽若干封，核对两个索引能否按词命中、词项表里有没有这个词。
    发现不一致就在后台重建并复查——日常靠导入触发器维护的索引可能悄悄不完整，而
    integrity-check 发现不了。每次进程只做一次；重建后仍核对不上的，说明不是重建能解决的
    问题，记入跳过名单，避免每次启动都误触发重建。"""
    t0 = time.time()
    bad = _store.search_probe()
    _migration['probe_bad'] = len(bad)
    if not bad:
        print(f'搜索索引自检通过（抽样 {SEARCH_PROBE_SAMPLE} 封以内，用时 {time.time() - t0:.2f} 秒）')
        return
    print(f'搜索索引自检发现不完整：{len(bad)} 封核对不上，后台重建搜索索引')
    still = _search_rebuild('probe', recheck=bad)
    _migration.update(status='done', probe_bad=len(still))
    if still:
        _store.probe_skip_add(still)
        _migration.update(error=f'搜索索引自检：{len(still)} 封邮件重建后仍核对不上')
        print(f'搜索索引自检：重建后仍有 {len(still)} 封核对不上，已记入跳过名单：{still[:20]}')


def _self_check_later():
    """等启动期的迁移（建索引 / 重建搜索索引）结束再做自检：重建期间索引本来就不完整"""
    try:
        time.sleep(SELF_CHECK_DELAY)
        while _migration['status'] == 'running':
            time.sleep(1)
        if _store.search_ready() and _store.email_count() > 0:
            _search_self_check()
    except Exception as e:
        traceback.print_exc()
        if _migration['status'] == 'running':
            _migration.update(status='error', error=str(e))
        else:
            _migration.update(error=f'搜索索引自检失败：{e}')


def _warm_up_later():
    """界面出来以后在后台把搜索要用的瘦结构读进系统缓存：冷启动后的第一次搜索不必现读磁盘。
    老库升级（后台重建搜索索引）期间不抢磁盘，等它结束再预热"""
    try:
        time.sleep(WARM_UP_DELAY)
        while _migration['status'] == 'running':
            time.sleep(1)
        ms = _store.warm_up()
        print(f'搜索预热完成：{ms:.0f} ms')
    except Exception:
        traceback.print_exc()


def _needs_background_work() -> bool:
    """启动后要在后台补做的事：缺覆盖索引 / 搜索索引要重建 / 旧全文索引还没清 / 存量修复没做过"""
    return not (_store.search_ready() and _store.search_stamped()
                and not _store.has_legacy_fts()
                and _store.has_stats_index() and _store.has_header_index()
                and _store.meta_get(REPAIR_STAMP) == REPAIR_DONE)


if _store.email_count() == 0 and not _store.list_archives():
    # 全新空库没有历史遗留，存量修复直接算做过
    _store.meta_set(REPAIR_STAMP, REPAIR_DONE)
if _needs_background_work():
    # 老库升级：后台建覆盖索引（统计 / 头字段搜索，含定义过旧需重建的）+ 回填分组键 +
    # 重建搜索索引 + 存量修复（全新空库这些都已在 Store 初始化时就位）
    _migration.update(status='running', phase='prepare', total=_store.email_count())
    threading.Thread(target=_migration_worker, daemon=True,
                     name='fox2md-migration').start()
if SELF_CHECK_DELAY > 0:
    threading.Thread(target=_self_check_later, daemon=True,
                     name='fox2md-search-check').start()
if WARM_UP_DELAY > 0:
    threading.Thread(target=_warm_up_later, daemon=True,
                     name='fox2md-warm-up').start()

WEB_DIR = Path(getattr(sys, '_MEIPASS', str(Path(__file__).resolve().parent.parent))) / 'web'
SKILL_DIR = Path(getattr(sys, '_MEIPASS', str(Path(__file__).resolve().parent.parent))) / 'skill'


# ── 电源策略：插电时让本进程退出 Windows 的节能降速，电池供电时保持系统默认 ──────
# 系统给进程降频（Power Throttling / EcoQoS）时，搜索这类要读盘、算一下的请求会明显变慢，
# 冷启动后的第一次搜索最吃亏。插电时没有省电的顾虑，明确退出；电池供电时不做任何特殊
# 处理，交给系统按默认策略节电。只改本进程，不动系统设置。
# FOX2MD_POWER_POLICY=off 关闭（A/B 对照用）。供电状态每隔一段时间重查一次：用着用着拔掉
# 电源，下一轮就恢复系统默认。
POWER_POLL_SEC = 60
_POWER_POLICY_ON = os.environ.get('FOX2MD_POWER_POLICY', 'on').strip().lower() != 'off'
_power = {'policy': 'on' if _POWER_POLICY_ON else 'off', 'source': 'unknown',
          'opted_out': False, 'error': ''}


def _power_source() -> str:
    """当前供电状态：'ac'（插电）/ 'battery' / 'unknown'。非 Windows 一律 unknown"""
    if os.name != 'nt':
        return 'unknown'
    try:
        import ctypes
        from ctypes import wintypes

        class _PowerStatus(ctypes.Structure):
            _fields_ = [('ACLineStatus', wintypes.BYTE), ('BatteryFlag', wintypes.BYTE),
                        ('BatteryLifePercent', wintypes.BYTE), ('Reserved', wintypes.BYTE),
                        ('BatteryLifeTime', wintypes.DWORD), ('BatteryFullLifeTime', wintypes.DWORD)]

        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.GetSystemPowerStatus.argtypes = [ctypes.c_void_p]
        k32.GetSystemPowerStatus.restype = wintypes.BOOL
        st = _PowerStatus()
        if not k32.GetSystemPowerStatus(ctypes.byref(st)):
            return 'unknown'
        return {1: 'ac', 0: 'battery'}.get(st.ACLineStatus, 'unknown')
    except Exception:
        return 'unknown'


def _set_power_throttle(opt_out: bool):
    """opt_out=True：退出节能降速（ControlMask 选中"执行速度"这项、StateMask 置 0）；
    False：恢复系统默认（两项都置 0）。返回 (是否成功, 失败原因)。
    系统不支持把这项设置读回来（GetProcessInformation 对它报参数错误），只能以设置是否成功为准"""
    try:
        import ctypes
        from ctypes import wintypes

        class _State(ctypes.Structure):
            _fields_ = [('Version', wintypes.DWORD), ('ControlMask', wintypes.DWORD),
                        ('StateMask', wintypes.DWORD)]

        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                              wintypes.DWORD]
        k32.SetProcessInformation.restype = wintypes.BOOL
        speed = 0x1  # PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        want = _State(1, speed, 0) if opt_out else _State(1, 0, 0)
        if not k32.SetProcessInformation(k32.GetCurrentProcess(), 4, ctypes.byref(want),
                                         ctypes.sizeof(want)):   # 4 = ProcessPowerThrottling
            return False, f'系统错误 {ctypes.get_last_error()}'
        return True, ''
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'


def _apply_power_policy():
    """按当前供电状态设置一次，状态变了在日志里留一行"""
    src = _power_source()
    want = src == 'ac'
    ok, err = _set_power_throttle(opt_out=want) if os.name == 'nt' else (False, '')
    opted_out = ok and want
    changed = (src, opted_out, err) != (_power['source'], _power['opted_out'], _power['error'])
    _power.update(source=src, opted_out=opted_out, error=err)
    if not changed:
        return
    if src == 'ac':
        line = '插电，本进程已退出节能降速' if ok else f'插电，但退出节能降速失败（{err}）'
    elif src == 'battery':
        line = '电池供电，保持系统默认的节能策略' if ok else f'电池供电，恢复系统默认失败（{err}）'
    else:
        line = '供电状态未知，保持系统默认的节能策略'
    print(f'电源策略：{line}')


def _power_policy_loop():
    try:
        while True:
            _apply_power_policy()
            time.sleep(POWER_POLL_SEC)
    except Exception:
        traceback.print_exc()


if _POWER_POLICY_ON:
    _apply_power_policy()
    threading.Thread(target=_power_policy_loop, daemon=True,
                     name='fox2md-power-policy').start()


# ── 鉴权：非同源（跨机/其他来源）访问 /api/* 需 X-API-Key ─────────────────────
@app.middleware('http')
async def api_key_guard(request, call_next):
    path = request.url.path
    if path.startswith('/api/') and path != '/api/health':
        origin = request.headers.get('origin', '')
        port_now = load_config().get('port', 8732)
        same_origin = origin in ('', f'http://127.0.0.1:{port_now}',
                                 f'http://localhost:{port_now}')
        if not same_origin:
            key = load_config().get('api_key', '')
            if key and request.headers.get('x-api-key') != key:
                return JSONResponse({'detail': 'API Key 无效或缺失'}, status_code=401)
    return await call_next(request)


# ── 文件选择（原生对话框，后台线程） ──────────────────────────────────────────
def _tk_file_dialog():
    """在子线程中打开 tkinter 多选文件对话框，返回路径列表"""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        paths = filedialog.askopenfilenames(
            title='选择 Foxmail 存档文件（可多选）',
            filetypes=[('Foxmail 存档', '*.fox'), ('所有文件', '*.*')],
        )
        root.destroy()
        return list(paths)
    except Exception as e:
        # 冻结环境 tkinter 初始化失败时把真实原因带回给前端
        return {'error': f'文件选择器初始化失败：{type(e).__name__}: {e}'}


def _tk_folder_dialog():
    """在子线程中打开文件夹选择对话框"""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        path = filedialog.askdirectory(title='选择包含 .fox 存档的文件夹')
        root.destroy()
        return path
    except Exception as e:
        return {'error': f'文件夹选择器初始化失败：{type(e).__name__}: {e}'}


@app.get('/api/tk-test')
async def tk_test():
    """tkinter 冻结环境自检：创建并销毁 Tk root，返回详细结果"""
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.update()
        root.destroy()
        return {'ok': True}
    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}


@app.post('/api/browse')
async def browse_file():
    """打开原生多选文件对话框，返回选中的 .fox 文件路径列表"""
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _tk_file_dialog)
    if isinstance(result, dict) and result.get('error'):
        raise HTTPException(500, result['error'])
    paths = result or []
    valid = [p for p in paths if is_fox_file(p)]
    skipped = len(paths) - len(valid)
    return {'paths': valid, 'skipped': skipped}


@app.post('/api/browse_folder')
async def browse_folder():
    """打开文件夹对话框，递归扫描其中全部 .fox"""
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _tk_folder_dialog)
    if isinstance(result, dict) and result.get('error'):
        raise HTTPException(500, result['error'])
    folder = result
    if not folder:
        return {'paths': []}
    valid = [str(p) for p in Path(folder).rglob('*.fox') if is_fox_file(p)]
    return {'paths': sorted(valid), 'folder': folder}


@app.get('/api/peek')
def peek_file(path: str = Query('')):
    """校验手动输入的 .fox 路径并返回基本信息（同步磁盘 IO，走线程池）"""
    p = Path(path.strip().strip('"'))
    if not p.exists():
        raise HTTPException(404, '文件不存在')
    if not is_fox_file(p):
        return {'path': str(p), 'warning': '该文件不是 .fox 存档（缺少 ARCF 头）'}
    return {'path': str(p), 'total': count_emails(p), 'size': os.path.getsize(p)}


@app.post('/api/diskcheck')
def disk_check(body: dict = Body(...)):
    """检查导出盘剩余空间是否足够容纳所选存档的导出内容"""
    paths = body.get('paths') or []
    sizes, counts, total = {}, {}, 0
    for p in paths:
        try:
            s = os.path.getsize(p)
            sizes[p] = s
            total += s
        except OSError:
            continue
    export_root = get_export_dir(load_config())
    export_root.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(str(export_root)).free
    need = total * 1.2
    return {'sizes': sizes, 'counts': counts, 'need': need, 'free': free,
            'export_root': str(export_root)}


# ── 解析任务（后台线程 + SSE 进度，支持批量） ──────────────────────────────────
def _unique_export_dir(export_root: Path, stem: str) -> Path:
    """为存档分配不冲突的导出目录"""
    d = export_root / stem
    n = 2
    while d.exists() and any(d.iterdir()):
        d = export_root / f'{stem}_{n}'
        n += 1
    return d


def _parse_worker(task_id: str, paths: list):
    """后台批量解析线程：每个 .fox 一个存档，全局 Message-ID 去重"""
    task = _tasks[task_id]
    export_root = get_export_dir(load_config())
    known_ids = _store.known_message_ids()
    t0 = time.time()

    try:
        _wait_file_repair()   # 后台正在整理导出目录里的文件时先等它
        for file_index, fox_path in enumerate(paths):
            if task.get('cancelled'):
                break
            source_name = Path(fox_path).name
            task.update({
                'file_index': file_index + 1, 'file_total': len(paths),
                'filename': source_name, 'current': 0, 'total': 0,
                'subject': '', 'file_status': 'running',
            })

            # 导出目录：同路径存档已登记且目录还在 → 一律复用原目录（附件必须落在登记
            # 目录里，界面只认它）；否则按文件名分配不冲突的新目录。先定目录再创建。
            # v2.3.5 及之前是先建好新目录才发现存档已登记，只把输出目录换回旧的，
            # 附件目录没跟着换——重复导入的附件因此全写进了没登记的目录。
            existing = _store.get_archive_by_path(fox_path)
            export_dir = None
            if existing and existing['export_dir']:
                old_dir = Path(existing['export_dir'])
                if old_dir.exists():
                    export_dir = old_dir
            if export_dir is None:
                export_dir = _unique_export_dir(export_root, Path(fox_path).stem)
            att_dir = export_dir / 'attachments'
            export_dir.mkdir(parents=True, exist_ok=True)
            archive_id = _store.insert_archive(
                name=export_dir.name, source_name=source_name, source_path=fox_path,
                total_size=os.path.getsize(fox_path), export_dir=str(export_dir),
            )

            archive = FoxArchive(fox_path)
            total = count_emails(fox_path)
            task['total'] = total
            imported = skipped = errors = 0
            file_known = set()  # 本文件新增的 Message-ID；事务提交后才并入全局集合
            with _store.transaction():
                for index, offset, raw in archive:
                    if task.get('cancelled'):
                        break
                    mail = parse_mail(index, offset, raw)

                    # 去重：其他存档已导入的、或本文件前面已经导入的同一封邮件，跳过
                    if is_dedup_key(mail.message_id) and (
                            mail.message_id in known_ids or mail.message_id in file_known):
                        skipped += 1
                        task.update({'current': index + 1, 'subject': (mail.subject or '')[:40]})
                        continue

                    try:
                        entry = export_mail(mail, export_dir, att_dir)
                        all_files = entry['attachment_files'] + entry.get('inline_files', [])
                        _store.insert_mail(source_name, mail, all_files, entry['md_file'],
                                           archive_id=archive_id)
                        file_known.add(mail.message_id)
                        imported += 1
                    except Exception:
                        errors += 1
                    task.update({'current': index + 1, 'subject': (mail.subject or '')[:40]})
                    if index % 10 == 0:
                        task['elapsed'] = time.time() - t0
            # 整个 .fox 一个事务：到这一步才提交（崩溃/异常时整文件回滚）
            known_ids.update(file_known)

            _store.update_archive_counts(archive_id, skipped)
            # 清单以库为准：同一存档重复导入是累加的，只写本次的条目会把之前的覆盖掉
            write_manifest(export_dir / 'manifest.json', _store.manifest_entries(archive_id),
                           source_name, total)
            task['file_status'] = 'cancelled' if task.get('cancelled') else 'done'
            task['imported'] = task.get('imported', 0) + imported
            task['skipped'] = task.get('skipped', 0) + skipped
            task['errors'] = task.get('errors', 0) + errors
            task['done_files'] = task.get('done_files', []) + [source_name]
            if task.get('cancelled'):
                break

        task['status'] = 'cancelled' if task.get('cancelled') else 'done'
        task['elapsed'] = time.time() - t0
        live = load_config()
        live['last_source'] = paths[0] if paths else ''
        save_config(live)
    except Exception as e:
        task['status'] = 'error'
        task['error'] = str(e)


@app.post('/api/parse')
def start_parse(body: dict = Body(...)):
    """启动批量解析任务"""
    paths = body.get('paths') or ([body['path']] if body.get('path') else [])
    paths = [p.strip() for p in paths if p and Path(p.strip()).exists()]
    if not paths:
        raise HTTPException(400, '没有有效的文件路径')
    bad = [p for p in paths if not is_fox_file(p)]
    if bad:
        raise HTTPException(400, f'存在非 .fox 存档文件：{Path(bad[0]).name}')

    # 强制路径：用户未显式设置导出目录时拒绝导入（防止静默写入系统默认盘）
    cfg = load_config()
    if not (cfg.get('export_dir') or os.environ.get('FOX2MD_EXPORT_DIR')):
        raise HTTPException(400, '导出目录尚未设置：请先到「设置 → 存储位置」配置导出目录')

    # 磁盘空间检查：导出内容约与源文件相当，剩余不足 1.15 倍时拒绝
    # 注意：先重建导出根目录（可能被用户清理删除），disk_usage 才不会抛路径不存在
    export_root = get_export_dir(cfg)
    export_root.mkdir(parents=True, exist_ok=True)
    need = sum(os.path.getsize(p) for p in paths) * 1.15
    free = shutil.disk_usage(str(export_root)).free
    if free < need:
        raise HTTPException(
            400, f'磁盘空间不足：约需 {need/1024/1024/1024:.1f}GB，'
                 f'导出目录所在盘仅剩 {free/1024/1024/1024:.1f}GB')

    # 导出根目录确保存在
    export_root.mkdir(parents=True, exist_ok=True)

    task_id = str(uuid.uuid4())[:8]
    _tasks[task_id] = {
        'status': 'running', 'current': 0, 'total': 0,
        'file_index': 0, 'file_total': len(paths), 'filename': '',
        'subject': '', 'errors': 0, 'elapsed': 0, 'imported': 0, 'skipped': 0,
        'done_files': [], 'source': paths[0],
        'export_dir': str(export_root),
    }
    t = threading.Thread(target=_parse_worker, args=(task_id, paths), daemon=True)
    t.start()
    return {'task_id': task_id}


@app.get('/api/parse/state/{task_id}')
async def parse_state(task_id: str):
    """普通 JSON 状态查询（供测试脚本/智能体轮询；前端用 SSE 版本）"""
    task = _tasks.get(task_id)
    if task is None:
        raise HTTPException(404, '任务不存在')
    return {k: task.get(k) for k in
            ('status', 'file_index', 'file_total', 'filename', 'current', 'total',
             'subject', 'imported', 'skipped', 'errors', 'elapsed', 'error',
             'export_dir')}


@app.get('/api/parse/status/{task_id}')
async def parse_status_sse(task_id: str):
    """SSE 流式推送解析进度（批量：文件级 + 邮件级双进度）"""
    if task_id not in _tasks:
        raise HTTPException(404, '任务不存在')

    async def event_stream():
        while True:
            task = _tasks.get(task_id, {})
            data = {
                'status': task.get('status', 'unknown'),
                'file_index': task.get('file_index', 0),
                'file_total': task.get('file_total', 0),
                'filename': task.get('filename', ''),
                'file_status': task.get('file_status', ''),
                'done_files': task.get('done_files', []),
                'current': task.get('current', 0),
                'total': task.get('total', 0),
                'subject': task.get('subject', ''),
                'imported': task.get('imported', 0),
                'skipped': task.get('skipped', 0),
                'errors': task.get('errors', 0),
                'elapsed': task.get('elapsed', 0),
                'export_dir': task.get('export_dir', ''),
                'error': task.get('error', ''),
            }
            yield f'data: {json.dumps(data, ensure_ascii=False)}\n\n'
            if data['status'] in ('done', 'error', 'cancelled'):
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(event_stream(), media_type='text/event-stream')


# ── 邮件列表 / 详情 / 搜索 ───────────────────────────────────────────────────
@app.get('/api/archives')
def list_archives():
    """已导入存档列表（含邮件数/占用空间），供侧栏管理与筛选"""
    return {'archives': _store.list_archives()}


@app.delete('/api/archives/{archive_id}')
def delete_archive(archive_id: int):
    """删除存档：清数据库记录 + 删除其导出目录（MD/纯文本/附件）"""
    arc = _store.get_archive(archive_id)
    if not arc:
        raise HTTPException(404, '存档不存在')
    _wait_file_repair()
    export_dir = _store.delete_archive(archive_id)
    removed = ''
    if export_dir and Path(export_dir).exists():
        shutil.rmtree(export_dir, ignore_errors=True)
        removed = export_dir
    return {'deleted': archive_id, 'export_dir_removed': removed}


@app.get('/api/sources')
def list_sources():
    return {'sources': _store.list_sources()}


# ── 查找清理：按条件筛选已转换邮件并删除 ──────────────────────────────────────
def _mail_export_files(mail: dict, export_dirs) -> list:
    """收集一封邮件在磁盘上的全部导出文件（md/纯文本/附件），返回存在的路径列表。

    优先用该邮件所属存档的导出目录精确解析，找不到时兜底遍历所有存档目录。
    """
    dirs = []
    own = mail.get('export_dir')
    if own:
        dirs.append(own)
    dirs.extend(d for d in export_dirs if d != own)
    files = []
    md_rel = mail.get('md_file') or ''
    if md_rel:
        files.append(md_rel)
        txt_rel = 'plaintext/' + Path(md_rel).name[:-3] + '.txt'
        files.append(txt_rel)
    files.extend(mail.get('attachment_files') or [])
    out = []
    for rel in files:
        for ed in dirs:
            p = Path(ed) / rel
            if p.exists():
                out.append(p)
                break
    return out


def _mail_export_size(mail: dict, export_dirs) -> int:
    return sum(f.stat().st_size for f in _mail_export_files(mail, export_dirs))


@app.post('/api/mail-cleanup/find')
def mail_cleanup_find(body: dict = Body(...)):
    """按条件筛选已转换邮件（条件 AND），附每封的磁盘占用"""
    archive_dirs = {a['id']: a.get('export_dir') for a in _store.list_archives()}
    export_dirs = [d for d in archive_dirs.values() if d]
    rows = _store.find_mails(
        archive_id=body.get('archive_id') or 0,
        sender=(body.get('sender') or '').strip(),
        subject=(body.get('subject') or '').strip(),
        date_from=(body.get('date_from') or '').strip(),
        date_to=(body.get('date_to') or '').strip(),
        min_mb=body.get('min_mb'),
        max_mb=body.get('max_mb'),
        limit=min(int(body.get('limit', 500)), 2000),
    )
    items = []
    total_bytes = 0
    for m in rows:
        m['export_dir'] = archive_dirs.get(m.get('archive_id'))
        size = _mail_export_size(m, export_dirs)
        total_bytes += size
        items.append({
            'id': m['id'], 'subject': m['subject'], 'from': m['from'],
            'date': m['date'], 'raw_size': m['raw_size'],
            'attachment_count': m['attachment_count'],
            'export_size': size,
        })
    return {'total': len(items), 'items': items, 'total_export_bytes': total_bytes}


@app.post('/api/mail-cleanup/delete')
def mail_cleanup_delete(body: dict = Body(...)):
    """删除选中的已转换邮件。

    mode=index: 仅移出索引（磁盘文件保留）
    mode=full : 连同导出文件（MD/纯文本/附件）一起删除
    """
    ids = [int(i) for i in (body.get('ids') or [])]
    mode = body.get('mode', 'full')
    if not ids:
        raise HTTPException(400, '未选择邮件')
    if mode not in ('index', 'full'):
        raise HTTPException(400, 'mode 仅支持 index / full')
    mails = _store.get_mails_by_ids(ids)
    if not mails:
        raise HTTPException(404, '所选邮件不存在（可能已被删除）')
    _wait_file_repair()

    freed = 0
    if mode == 'full':
        archive_dirs = {a['id']: a.get('export_dir') for a in _store.list_archives()}
        export_dirs = [d for d in archive_dirs.values() if d]
        for m in mails:
            m['export_dir'] = m.get('export_dir') or archive_dirs.get(m.get('archive_id'))
            for f in _mail_export_files(m, export_dirs):
                try:
                    freed += f.stat().st_size
                    f.unlink()
                except OSError:
                    pass
            # 清理可能因此变空的附件目录
            if m.get('attachment_files') and m.get('export_dir'):
                att_dir = Path(m['export_dir']) / Path(m['attachment_files'][0]).parent
                try:
                    if att_dir.exists() and not any(att_dir.iterdir()):
                        att_dir.rmdir()
                except OSError:
                    pass
    deleted = _store.delete_mails([m['id'] for m in mails])
    return {'deleted': deleted, 'mode': mode, 'freed_bytes': freed}


@app.get('/api/stats')
def stats(source: str = Query(''), archive_id: int = Query(0)):
    if not archive_id and not source:
        archives = _store.list_archives()
        if not archives:
            return {'total': 0}
        source = ''
    return _store.stats(source, archive_id)


@app.get('/api/mails')
def list_mails(
    source: str = Query(''),
    archive_id: int = Query(0),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=2000),
    search: str = Query(''),
    order: str = Query('date_desc'),
    group: str = Query(''),
    scope: str = Query('auto'),
    budget_ms: int = Query(0, ge=0, le=60000),
):
    """scope: header（仅头字段）/ auto（头字段+正文）/ deep（同 auto，留给旧调用方）
    budget_ms: 时间预算（毫秒），超时返回 409；不传 = 不限时"""
    if scope not in ('header', 'auto', 'deep'):
        raise HTTPException(400, 'scope 仅支持 header / auto / deep')
    if not archive_id and not source:
        archives = _store.list_archives()
        if not archives:
            if group:
                return {'total': 0, 'group': group, 'groups': [], 'scope': scope}
            return {'total': 0, 'page': page, 'per_page': per_page, 'items': [], 'scope': scope}
    if group and group not in ('subject', 'from', 'to'):
        raise HTTPException(400, 'group 仅支持 subject / from / to')
    try:
        return _store.list_mails(source, archive_id, page, per_page, search, order, group,
                                 search_scope=scope, budget_ms=budget_ms)
    except SearchTimeout:
        raise HTTPException(409, '搜索超时，请稍后重试')


@app.get('/api/mails/group_members')
def list_group_members(
    group: str = Query(...),
    key: str = Query(''),
    source: str = Query(''),
    archive_id: int = Query(0),
    page: int = Query(1, ge=1),
    per_page: int = Query(2000, ge=1, le=2000),
    search: str = Query(''),
    order: str = Query('date_desc'),
    scope: str = Query('header'),
    budget_ms: int = Query(0, ge=0, le=60000),
):
    """分组视图下的成员过滤：默认仅头字段（留给旧调用方）；界面有搜索词时传 scope=auto，
    与分组头同一口径"""
    if group not in ('subject', 'from', 'to'):
        raise HTTPException(400, 'group 仅支持 subject / from / to')
    if scope not in ('header', 'auto', 'deep'):
        raise HTTPException(400, 'scope 仅支持 header / auto / deep')
    try:
        return _store.list_group_members(group, key, source, archive_id, search,
                                         page, per_page, order,
                                         search_scope=scope, budget_ms=budget_ms)
    except SearchTimeout:
        raise HTTPException(409, '搜索超时，请稍后重试')


@app.get('/api/mails/{mail_id}')
def get_mail(mail_id: int):
    mail = _store.get_mail(mail_id)
    if not mail:
        raise HTTPException(404, '邮件不存在')
    return mail


# ── 附件下载 ─────────────────────────────────────────────────────────────────
def _safe_attachment_response(full: Path, display_name: str) -> FileResponse:
    resp = FileResponse(str(full), filename=display_name)
    # 导出文件一经写入不再变更，允许浏览器缓存（HTML 视图内嵌图翻页不重复下载）
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    return resp


def _resolve_export_file(rel: str, own_dir: str, all_dirs: list) -> Optional[Path]:
    """在导出目录中定位一个相对路径文件；带防目录穿越校验"""
    for ed in ([own_dir] if own_dir else []) + [d for d in all_dirs if d != own_dir]:
        if not ed:
            continue
        root = Path(ed)
        full = root / rel
        try:
            resolved = full.resolve()
            if not resolved.is_relative_to(root.resolve()):
                continue
        except OSError:
            continue
        if resolved.exists():
            return resolved
    return None


@app.get('/api/attachment/{mail_id}/{filename:path}')
def download_attachment(mail_id: int, filename: str):
    view = _store.get_mail_attachment_view(mail_id)
    if not view:
        raise HTTPException(404, '邮件不存在')
    all_dirs = [a.get('export_dir') for a in _store.list_archives() if a.get('export_dir')]
    own_dir = view.get('export_dir')
    # 1) 按登记的附件清单精确/后缀匹配
    for rel in view['attachment_files'] or []:
        if rel == filename or rel.endswith(filename) or filename in rel:
            full = _resolve_export_file(rel, own_dir, all_dirs)
            if full:
                return _safe_attachment_response(full, Path(rel).name)
    # 2) 兜底：按相对路径直接找（内嵌图等未登记文件）
    full = _resolve_export_file(filename, own_dir, all_dirs)
    if full:
        return _safe_attachment_response(full, Path(filename).name)
    raise HTTPException(404, '附件不存在')


@app.get('/api/mails/{mail_id}/attachments/zip')
def download_attachments_zip(mail_id: int):
    """把一封邮件的全部附件打包为 zip 下载。

    打包到临时文件再由 FileResponse 流式发出：zipfile 对不可回寻流的支持
    在部分 Python 版本上会产生损坏的中心目录，文件路径是最稳妥的实现；
    响应发送完毕后由后台任务删除临时文件，不占常驻内存。
    """
    view = _store.get_mail_attachment_view(mail_id)
    if not view:
        raise HTTPException(404, '邮件不存在')
    all_dirs = [a.get('export_dir') for a in _store.list_archives() if a.get('export_dir')]
    own_dir = view.get('export_dir')
    entries = []
    used = set()
    for rel in view['attachment_files'] or []:
        full = _resolve_export_file(rel, own_dir, all_dirs)
        if not full:
            continue
        name = Path(rel).name
        arc, n = name, 1
        while arc in used:
            stem, ext = os.path.splitext(name)
            arc = f'{stem}_{n}{ext}'
            n += 1
        used.add(arc)
        entries.append((arc, full))
    if not entries:
        raise HTTPException(404, '没有可下载的附件文件')

    fd, tmp_path = tempfile.mkstemp(suffix='.zip', prefix='fox2md_zip_')
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for arc, full in entries:
                zf.write(str(full), arcname=arc)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

    subject = view.get('subject') or ''
    safe = re.sub(r'[\\/:*?"<>|\r\n]+', '_', subject).strip('. ')[:40]
    zip_name = f'{safe}_attachments.zip' if safe else 'attachments.zip'
    return FileResponse(
        tmp_path, media_type='application/zip', filename=zip_name,
        background=BackgroundTask(os.unlink, tmp_path))


# ── 点击打开 ─────────────────────────────────────────────────────────────────
# 点击附件 = 用系统默认程序打开它的临时副本（导出目录里的原文件不动）。副本打上
# "来自网络"标记（Zone.Identifier）：系统据此让 Office/PDF 阅读器以受保护视图打开、
# 对高危类型弹窗确认——与从浏览器下载下来的文件同级。临时副本在下次启动时清理。
_OPEN_TMP_ROOT = Path(tempfile.gettempdir()) / 'FoxConverter' / 'open'
# 与浏览器下载的文件一致的内容（按字节写：文本模式在 Windows 上会把 \r\n 写成 \r\r\n）
_ZONE_ID_CONTENT = b'[ZoneTransfer]\r\nZoneId=3\r\n'
# 能直接运行的类型不自动打开："来自网络"标记挡不住它们执行，改走下载由用户自己确认
_UNSAFE_OPEN_EXTS = {
    '.exe', '.bat', '.cmd', '.com', '.msi', '.msp', '.mst', '.scr', '.pif', '.cpl',
    '.hta', '.jar', '.js', '.jse', '.vbs', '.vbe', '.wsf', '.wsh', '.ps1', '.psm1',
    '.ps1xml', '.lnk', '.reg', '.inf', '.scf', '.msc', '.gadget', '.application',
    '.appref-ms', '.xbap', '.py', '.pyw', '.pyc', '.pyz',
}


def _mark_from_web(path: Path) -> bool:
    """写入"来自网络"标记（NTFS 备用数据流 Zone.Identifier）。只处理本程序临时目录里的
    文件。非 NTFS 或被安全软件拦截时写不上，返回 False（此时等同从导出目录里直接打开，
    本来也没有标记）"""
    try:
        # 先确认这个文件确实在临时目录里（不在就拒绝），再在目录内拼出数据流的名字：
        # 副本名 → 副本名:Zone.Identifier
        rel = path.resolve().relative_to(_OPEN_TMP_ROOT.resolve())
        (_OPEN_TMP_ROOT / rel.parent / (rel.name + ':Zone.Identifier')).write_bytes(_ZONE_ID_CONTENT)
        return True
    except (OSError, ValueError):
        return False


def _cleanup_open_tmp():
    """清掉以前点击打开留下的临时副本（正被别的程序占用的删不掉，跳过即可）"""
    shutil.rmtree(_OPEN_TMP_ROOT, ignore_errors=True)


threading.Thread(target=_cleanup_open_tmp, daemon=True, name='fox2md-tmpclean').start()


@app.post('/api/mails/{mail_id}/attachments/open')
def open_attachment(request: Request, mail_id: int, body: dict = Body(...)):
    """用系统默认程序打开一个附件的临时副本。

    这是桌面上的动作，只对界面（同源请求）开放，不提供给智能体调用；
    rel 必须是该邮件登记的附件路径（不接受任意路径）。"""
    port_now = load_config().get('port', 8732)
    if request.headers.get('origin', '') not in (f'http://127.0.0.1:{port_now}',
                                                 f'http://localhost:{port_now}'):
        raise HTTPException(403, '仅界面内可调用')
    rel = str(body.get('rel') or '').strip()
    view = _store.get_mail_attachment_view(mail_id)
    if not view:
        raise HTTPException(404, '邮件不存在')
    files = view['attachment_files'] or []
    if rel not in files:
        raise HTTPException(400, '附件不属于这封邮件')
    if Path(rel).suffix.lower() in _UNSAFE_OPEN_EXTS:
        raise HTTPException(415, '这类文件可能包含可执行的程序，请下载后确认安全再打开')
    full = _resolve_export_file(
        rel, view.get('export_dir'),
        [a.get('export_dir') for a in _store.list_archives() if a.get('export_dir')])
    if not full:
        raise HTTPException(404, '附件文件不存在')
    # 用邮件里原始的文件名（存盘名可能被截短过）；内嵌图没有登记原名，用存盘名
    i = files.index(rel)
    names = view['attachment_names']
    tmp_name = _safe_filename(names[i] if i < len(names) else Path(rel).name, maxlen=120)
    tmp_dir = _OPEN_TMP_ROOT / uuid.uuid4().hex[:12]
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / tmp_name
    shutil.copyfile(str(full), str(tmp))
    protected = _mark_from_web(tmp)
    try:
        os.startfile(str(tmp))
    except OSError as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(500, f'系统没有能打开它的程序（{e}）')
    return {'name': tmp_name, 'protected': protected}



# ── 设置 ─────────────────────────────────────────────────────────────────────
@app.get('/api/health')
def health():
    """探活：供本机前端与外部智能体使用。保持最轻——init 第一个请求就是它，
    不能让它承担聚合（旧版这里做全表 SUM，冷缓存下 7 秒拖住整个启动）。"""
    return {
        'app': 'Fox Converter',
        'version': '2.4.0',
        'archives': len(_store.list_archives()),
        'emails': _store.email_count(),
        'auth_required': bool(load_config().get('api_key')),
        'port': load_config().get('port', 8732),
        # 电源策略的实际状态（排障与 A/B 对照用）：source = ac / battery / unknown
        'power': dict(_power),
    }


@app.get('/api/migration/status')
async def migration_status():
    """索引升级进度（前端据此提示"正在优化搜索索引"）。search_ready 为假时搜索退回逐行
    LIKE，慢但结果完整"""
    return dict(_migration, search_ready=_store.search_ready())


@app.get('/api/agent-key')
def get_agent_key():
    """获取（不存在则生成）Agent 接入 API Key"""
    cfg = load_config()
    if not cfg.get('api_key'):
        import secrets
        cfg['api_key'] = secrets.token_hex(16)
        save_config(cfg)
    return {
        'api_key': cfg['api_key'],
        'port': cfg.get('port', 8732),
        'auth_required': True,
        'archives': len(_store.list_archives()),
        'emails': _store.stats().get('total', 0),
        'skill_url': f'http://127.0.0.1:{cfg.get("port", 8732)}/skill/download',
    }


@app.post('/api/agent-key/regenerate')
def regenerate_agent_key():
    import secrets
    cfg = load_config()
    cfg['api_key'] = secrets.token_hex(16)
    save_config(cfg)
    return {'api_key': cfg['api_key']}


@app.get('/skill/SKILL.md')
def skill_md():
    f = SKILL_DIR / 'SKILL.md'
    if not f.exists():
        raise HTTPException(404, '技能文件缺失')
    return FileResponse(str(f), media_type='text/markdown')


@app.get('/skill/download')
def skill_download():
    """打包技能为 zip 供智能体下载安装"""
    f = SKILL_DIR / 'SKILL.md'
    if not f.exists():
        raise HTTPException(404, '技能文件缺失')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        z.write(str(f), 'fox-converter/SKILL.md')
    buf.seek(0)
    return StreamingResponse(
        buf, media_type='application/zip',
        headers={'Content-Disposition': 'attachment; filename=fox-converter-skill.zip'},
    )


def _dir_size(p: Path) -> int:
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


_dir_size_cache = {'path': None, 'size': None, 'at': 0.0}
_dir_size_lock = threading.Lock()
_dir_size_worker = {'thread': None}


def _dir_size_refresh_async(export_dir: Path):
    """后台线程遍历目录算体积（11GB+ 目录要 8 秒，不能在请求路径上做）；
    同一目录已有线程在跑则不重复启动。"""
    with _dir_size_lock:
        if (_dir_size_worker['thread'] is not None
                and _dir_size_worker['thread'].is_alive()
                and _dir_size_cache['path'] == str(export_dir)):
            return
        _dir_size_cache['path'] = str(export_dir)
        _dir_size_cache['at'] = time.time()

        def work():
            try:
                size = _dir_size(export_dir) if export_dir.exists() else 0
                _dir_size_cache['size'] = size
            except OSError:
                _dir_size_cache['size'] = 0

        t = threading.Thread(target=work, daemon=True, name='fox2md-dirsize')
        _dir_size_worker['thread'] = t
        t.start()


@app.get('/api/paths')
def get_paths():
    """存储位置信息。导出目录体积由后台线程计算：首次返回 null（前端显示「计算中」），
    缓存超过 5 分钟则触发后台刷新并立即返回旧值——请求本身恒为毫秒级。"""
    cfg = load_config()
    data_dir = get_data_dir(cfg)
    export_dir = get_export_dir(cfg)
    db_file = get_db_path(cfg)
    if (_dir_size_cache['path'] != str(export_dir)
            or time.time() - _dir_size_cache['at'] > 300
            or _dir_size_cache['size'] is None):
        _dir_size_refresh_async(export_dir)
    return {
        'data_dir': str(data_dir),
        'data_size': db_file.stat().st_size if db_file.exists() else 0,
        'export_dir': str(export_dir),
        'export_size': _dir_size_cache['size'],
        'export_size_ready': _dir_size_cache['size'] is not None,
        # 导出目录是否已由用户显式设置（未设置时不允许导入，防止误写系统默认盘）
        'export_configured': bool(cfg.get('export_dir')),
        'data_configured': bool(cfg.get('data_dir')),
    }


@app.post('/api/browse_dir')
async def browse_dir():
    """通用文件夹选择对话框"""
    loop = asyncio.get_event_loop()
    folder = await loop.run_in_executor(None, _tk_folder_dialog)
    return {'path': folder or ''}


@app.post('/api/migrate')
def migrate(body: dict = Body(...)):
    """迁移存储位置。

    data_dir: 在线复制数据库并即时切换（无需重启）。
    export_dir: 旧目录存在且有文件→后台复制后切换；旧目录不存在/为空→直接切换。
    """
    _wait_file_repair()
    cfg = load_config()
    result = {}

    new_data = (body.get('data_dir') or '').strip()
    if new_data:
        target = Path(new_data)
        target.mkdir(parents=True, exist_ok=True)
        src_db = get_db_path(cfg)
        old_db = get_db_path(cfg)  # 旧库路径（必须在改配置前捕获）
        dst_db = target / 'foxmail2md.db'
        import sqlite3
        src = sqlite3.connect(str(src_db))
        dst = sqlite3.connect(str(dst_db))
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        cfg['data_dir'] = str(target)
        save_config(cfg)
        # 即时切换到新库（无需重启）；确认可用后清理旧库文件释放空间
        global _store
        new_store = Store(dst_db)
        try:
            new_store.stats('')
        except Exception:
            new_store = None
        if new_store is not None:
            old_store, _store = _store, new_store
            # 显式关闭旧库连接（新模型不再依赖 GC），再清理文件释放空间；
            # 可能仍被杀软实时扫描短暂锁定，重试数秒
            old_store.close()
            import gc
            for suffix in ('', '-shm', '-wal'):
                for _ in range(8):
                    try:
                        os.remove(str(old_db) + suffix)
                        break
                    except PermissionError:
                        gc.collect()
                        time.sleep(0.5)
                    except OSError:
                        break
            result['data_dir'] = {'target': str(target), 'status': 'switched',
                                  'note': '已即时生效，无需重启'}
        else:
            result['data_dir'] = {'target': str(target), 'status': 'copied',
                                  'note': '已复制，重启后生效'}

    new_export = (body.get('export_dir') or '').strip()
    if new_export:
        target = Path(new_export)
        if target.exists() and any(target.iterdir()):
            raise HTTPException(400, '目标导出目录非空，请选择空文件夹')
        old_root = get_export_dir(cfg)
        has_content = old_root.exists() and any(old_root.iterdir())
        if has_content:
            # 旧目录有数据：后台复制后切换
            task_id = str(uuid.uuid4())[:8]
            _tasks[task_id] = {'status': 'running', 'kind': 'migrate-export',
                               'old_root': str(old_root), 'new_root': str(target),
                               'copied': 0}
            threading.Thread(target=_migrate_export_worker,
                             args=(task_id, old_root, target), daemon=True).start()
            result['export_dir'] = {'task_id': task_id, 'status': 'running',
                                    'note': '后台复制中，完成后自动切换'}
        else:
            # 旧目录不存在或为空：直接切换（常见于首次配置/清理后）
            target.mkdir(parents=True, exist_ok=True)
            cfg['export_dir'] = str(target)
            save_config(cfg)
            result['export_dir'] = {'target': str(target), 'status': 'switched',
                                    'note': '已即时生效'}
    return result


def _migrate_export_worker(task_id: str, old_root: Path, target: Path):
    task = _tasks[task_id]
    try:
        target.mkdir(parents=True, exist_ok=True)
        items = [p for p in old_root.rglob('*') if p.is_file()]
        task['total'] = len(items)
        for i, src in enumerate(items):
            rel = src.relative_to(old_root)
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(dst))
            task['copied'] = i + 1
        # 切换 DB 中的绝对路径
        with _store._conn() as c:
            c.execute('UPDATE archives SET export_dir = REPLACE(export_dir, ?, ?)',
                      (str(old_root), str(target)))
        cfg = load_config()
        cfg['export_dir'] = str(target)
        save_config(cfg)
        shutil.rmtree(old_root, ignore_errors=True)
        task['status'] = 'done'
    except Exception as e:
        task['status'] = 'error'
        task['error'] = str(e)


@app.get('/api/migrate/status/{task_id}')
async def migrate_status(task_id: str):
    task = _tasks.get(task_id, {})
    return {'status': task.get('status', 'unknown'),
            'copied': task.get('copied', 0), 'total': task.get('total', 0),
            'error': task.get('error', '')}


@app.get('/api/settings')
def get_settings():
    return load_config()


@app.put('/api/settings')
def update_settings(body: dict = Body(...)):
    live = load_config()
    live.update(body)
    save_config(live)
    return live


# ── 静态前端（禁缓存：本地应用，避免浏览器拿着旧 JS/CSS 出现样式与逻辑错乱） ──
class NoCacheStaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers['Cache-Control'] = 'no-cache, max-age=0, must-revalidate'
        return resp


if WEB_DIR.exists():
    app.mount('/', NoCacheStaticFiles(directory=str(WEB_DIR), html=True), name='web')
