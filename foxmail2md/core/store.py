# -*- coding: utf-8 -*-
"""SQLite 邮件索引 + FTS5 trigram 搜索（头字段 / 正文两个独立索引）

性能设计：
- 线程本地持久连接：FastAPI 同步端点跑在Starlette线程池里，连接随线程复用，
  PRAGMA 只在建连时设置一次（旧实现每方法开关连接、每次重设 WAL 且从不关闭）。
- 事务显式控制：isolation_level=None + BEGIN IMMEDIATE，导入按 .fox 文件粒度
  批量提交（旧实现每封邮件一次连接+提交=一次 fsync）。
- 列表/分组查询只取头字段列，正文仅在详情与搜索路径读取（旧实现 SELECT *
  连列表页也拖三份正文列，分组视图一次拖 2000 封全文）。
- 搜索走两个独立的 FTS5 trigram 索引（头字段 / 正文；external content + 触发器同步，
  支持中英文子串），各配一张词项表让一两个字的查询也能走索引；命中 id 先写进本连接的
  临时表，计数和取页再基于它，取页只扫覆盖索引、不读含正文的大行。索引没就绪时
  （老库升级中）退回 LIKE。详见 SEARCH_TRIGGER_STMTS 上方的说明。
- 分组键（规范化主题 / 提取邮箱地址）在写入时预计算并存索引列，分组走
  SQL GROUP BY（旧实现前端取 2000 封在浏览器分组，超出部分不可见）。
"""
import json
import re
import sqlite3
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Optional


def _next_key(prefix: str) -> Optional[str]:
    """前缀范围的上界（开区间）：最后一个字符加一。UTF-8 的大小顺序与码点顺序一致，
    所以按码点算即可；跳过代理区（那一段存不进 SQLite）。上界超出 Unicode 范围
    （前缀正好以最大码点结尾）时没有上界，返回 None"""
    cp = ord(prefix[-1]) + 1
    if cp > 0x10FFFF:
        return None
    if 0xD800 <= cp <= 0xDFFF:
        cp = 0xE000
    return prefix[:-1] + chr(cp)


def _is_interrupt(err: sqlite3.Error) -> bool:
    """是不是时间预算到了、被 progress_handler 主动中断的查询"""
    msg = str(err).lower()
    return 'interrupt' in msg or 'interrupted' in msg

SCHEMA = """
CREATE TABLE IF NOT EXISTS archives (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    source_name   TEXT NOT NULL,
    source_path   TEXT,
    email_total   INTEGER DEFAULT 0,
    skipped       INTEGER DEFAULT 0,
    total_size    INTEGER DEFAULT 0,
    export_dir    TEXT,
    created_at    TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS emails (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    archive_id    INTEGER DEFAULT 0,
    source_file   TEXT NOT NULL,
    mail_index    INTEGER NOT NULL,
    message_id    TEXT,
    subject       TEXT,
    from_addr     TEXT,
    to_addr       TEXT,
    cc_addr       TEXT,
    date_iso      TEXT,
    date_text     TEXT,
    has_attachments   INTEGER DEFAULT 0,
    attachment_count  INTEGER DEFAULT 0,
    attachment_files  TEXT,    -- JSON array of relative paths
    attachment_names  TEXT,    -- JSON array of filenames
    body_text     TEXT,
    body_html     TEXT,
    body_md       TEXT,
    md_file       TEXT,
    source_offset INTEGER,
    raw_size      INTEGER,
    parse_error   TEXT,
    norm_subject  TEXT,         -- 分组键：剥 Re:/转发 前缀的主题
    from_key      TEXT,         -- 分组键：<> 内邮箱地址
    to_key        TEXT,         -- 分组键：<> 内邮箱地址
    created_at    TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_emails_source ON emails(source_file);
CREATE INDEX IF NOT EXISTS idx_emails_date ON emails(date_iso);
CREATE INDEX IF NOT EXISTS idx_emails_from ON emails(from_addr);
CREATE INDEX IF NOT EXISTS idx_emails_msgid ON emails(message_id);
CREATE INDEX IF NOT EXISTS idx_emails_archive ON emails(archive_id);
CREATE INDEX IF NOT EXISTS idx_emails_archive_date ON emails(archive_id, date_iso);
CREATE INDEX IF NOT EXISTS idx_archives_path ON archives(source_path);
CREATE VIRTUAL TABLE IF NOT EXISTS emails_fts_header USING fts5(
    subject, from_addr, to_addr,
    content='emails', content_rowid='id',
    tokenize='trigram'
);
CREATE VIRTUAL TABLE IF NOT EXISTS emails_fts_body USING fts5(
    body_text, body_md,
    content='emails', content_rowid='id',
    tokenize='trigram'
);
CREATE TABLE IF NOT EXISTS terms_header(term TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS terms_body(term TEXT PRIMARY KEY) WITHOUT ROWID;
"""

# ── 搜索索引（v2.4.0）：两个独立的三元组全文索引 + 各自的词项表 ───────────────
# 头字段索引（主题/发件人/收件人）与正文索引（纯文本/Markdown）分开：只搜头字段时
# 不必碰正文索引的命中记录。索引值末尾一律补两个空格——三元组只收连续三个字符，
# 不补的话正文恰好以某个一两个字结尾时，按它搜找不到开头的三元组（实测会漏）。
# 词项表收索引里全部不同的三元组：一两个字的查询凑不出三元组，先按前缀范围从词项表
# 列出所有以它开头的三元组，再做 OR 匹配。三元组索引自带的前缀查询（'会议*'）
# 并不等价于"以会议开头的三元组"，不能用。
#
# 同步触发器只允许在索引就绪后创建：对"从未进过索引"的行执行 fts5 'delete' 命令
# 会报 database disk image is malformed，老库升级必须先全量重建索引，再挂触发器。
# 'delete' 命令必须带入索引时一模一样的值（同样补两个空格）。
# 触发器只管索引，词项表由 insert_mail 在同一事务里补（见 _add_terms）。应用内没有"入库后
# 再改主题 / 收发件人 / 正文"的路径（存量修复只动文件登记列和删除）；将来若加，更新后必须
# 接着补词项，否则新带进来的三元组不在词项表里，一两个字的搜索会漏。
# 触发器体内含分号，必须整体作为单条语句执行（不能按分号切分）。
SEARCH_TRIGGER_STMTS = [
    """CREATE TRIGGER IF NOT EXISTS emails_fts_header_ai AFTER INSERT ON emails BEGIN
    INSERT INTO emails_fts_header(rowid, subject, from_addr, to_addr) VALUES (
        new.id, COALESCE(new.subject, '') || '  ',
        COALESCE(new.from_addr, '') || '  ', COALESCE(new.to_addr, '') || '  ');
END""",
    """CREATE TRIGGER IF NOT EXISTS emails_fts_header_ad AFTER DELETE ON emails BEGIN
    INSERT INTO emails_fts_header(emails_fts_header, rowid, subject, from_addr, to_addr) VALUES (
        'delete', old.id, COALESCE(old.subject, '') || '  ',
        COALESCE(old.from_addr, '') || '  ', COALESCE(old.to_addr, '') || '  ');
END""",
    """CREATE TRIGGER IF NOT EXISTS emails_fts_header_au AFTER UPDATE OF subject, from_addr, to_addr ON emails BEGIN
    INSERT INTO emails_fts_header(emails_fts_header, rowid, subject, from_addr, to_addr) VALUES (
        'delete', old.id, COALESCE(old.subject, '') || '  ',
        COALESCE(old.from_addr, '') || '  ', COALESCE(old.to_addr, '') || '  ');
    INSERT INTO emails_fts_header(rowid, subject, from_addr, to_addr) VALUES (
        new.id, COALESCE(new.subject, '') || '  ',
        COALESCE(new.from_addr, '') || '  ', COALESCE(new.to_addr, '') || '  ');
END""",
    """CREATE TRIGGER IF NOT EXISTS emails_fts_body_ai AFTER INSERT ON emails BEGIN
    INSERT INTO emails_fts_body(rowid, body_text, body_md) VALUES (
        new.id, COALESCE(new.body_text, '') || '  ', COALESCE(new.body_md, '') || '  ');
END""",
    """CREATE TRIGGER IF NOT EXISTS emails_fts_body_ad AFTER DELETE ON emails BEGIN
    INSERT INTO emails_fts_body(emails_fts_body, rowid, body_text, body_md) VALUES (
        'delete', old.id, COALESCE(old.body_text, '') || '  ', COALESCE(old.body_md, '') || '  ');
END""",
    """CREATE TRIGGER IF NOT EXISTS emails_fts_body_au AFTER UPDATE OF body_text, body_md ON emails BEGIN
    INSERT INTO emails_fts_body(emails_fts_body, rowid, body_text, body_md) VALUES (
        'delete', old.id, COALESCE(old.body_text, '') || '  ', COALESCE(old.body_md, '') || '  ');
    INSERT INTO emails_fts_body(rowid, body_text, body_md) VALUES (
        new.id, COALESCE(new.body_text, '') || '  ', COALESCE(new.body_md, '') || '  ');
END""",
]

# 搜索索引重建标记（schema_meta.search_rebuilt_by）：当前这套索引与词项表是经 v2.4.0 起的
# 完整重建建立的（全新空库此后由触发器逐封建立，同样视为完整）。没有标记的库一律在后台
# 重建一次——v2.3.x 的旧索引曾发现按词漏结果且原因未能定位，不能沿用。
SEARCH_REBUILD_STAMP = '2.4.0'
# 每次启动抽查多少封邮件（约 1% 的邮件受影响时，300 封的样本单次发现的概率约 95%）
SEARCH_PROBE_SAMPLE = 300
# 自检探针：开头第一段连续的英文数字 / 汉字，各取前三个字符作三元组
_PROBE_ASCII = re.compile(r'[A-Za-z0-9]{3,}')
_PROBE_CJK = re.compile(r'[\u4e00-\u9fff]{3,}')

INSERT_SQL = """
INSERT INTO emails (
    archive_id,
    source_file, mail_index, message_id, subject, from_addr, to_addr, cc_addr,
    date_iso, date_text, has_attachments, attachment_count, attachment_files,
    attachment_names, body_text, body_html, body_md, md_file, source_offset,
    raw_size, parse_error, norm_subject, from_key, to_key
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

# 覆盖索引（统计聚合 / 头字段搜索）：让查询只扫瘦索引，不碰含正文的大表叶页。
# 两者都不放进 SCHEMA 同步建——已有数据的老库建索引要扫全表（万封级冷缓存十余秒），
# 会拖过 launcher 的 20 秒启动监督；老库由后台线程 build_stats_index() /
# build_header_index() 构建。
STATS_INDEX_SQL = (
    'CREATE INDEX IF NOT EXISTS idx_emails_stats '
    'ON emails(archive_id, has_attachments, attachment_count, raw_size, date_iso)'
)
# 头字段索引：打字层（主题/发件人/收件人 LIKE）专用。两条设计要点：
# - 以 date_iso 打头：分页句可按索引顺序提前终止，不必排序；
# - 含列表列：否则取一页要回表读含正文的大行，冷缓存下一页就是一两百毫秒。
# 规划器对"按存档"查询仍会选"存档索引 + 回表"，所以头字段查询在索引可用时
# 用 INDEXED BY 强制走它（见 _header_hint）。
HEADER_INDEX_COLS = ('date_iso', 'archive_id', 'subject', 'from_addr', 'to_addr',
                     'norm_subject', 'from_key', 'to_key', 'mail_index', 'date_text',
                     'has_attachments', 'attachment_count')
HEADER_INDEX_SQL = ('CREATE INDEX IF NOT EXISTS idx_emails_header ON emails('
                    + ', '.join(HEADER_INDEX_COLS) + ')')

# 列表/分组等只需要头字段的场合使用，避免拖出三份正文列
LIST_COLS = (
    'id, mail_index, subject, from_addr, date_iso, date_text, '
    'has_attachments, attachment_count'
)
# 查找清理需要 md_file/attachment_files/archive_id，但同样不需要正文
CLEAN_COLS = (
    'id, archive_id, subject, from_addr, date_iso, date_text, raw_size, '
    'attachment_count, md_file, attachment_files'
)

GROUP_COL = {'subject': 'norm_subject', 'from': 'from_key', 'to': 'to_key'}
# 各分组列自己的单列索引：全部存档分组时沿它有序分组，不读大行
GROUP_IDX = {'subject': 'idx_emails_norm_subject', 'from': 'idx_emails_from_key',
             'to': 'idx_emails_to_key'}
# 列表排序。分页句走日期打头的覆盖索引，按索引顺序扫、够一页就停
ORDER_CLAUSE = {'date_desc': 'date_iso DESC', 'date_asc': 'date_iso ASC', 'subject': 'subject'}

# 与前端 normSubject/addrKey 逻辑保持一致（剥 Re:/转发 前缀与【】标签、提取地址）
_RE_PREFIX = re.compile(r'^\s*((re|fw|fwd|aw|sv)\s*[:：]\s*)', re.I)
_CN_PREFIX = re.compile(r'^\s*(回复|转发|答复|转送)\s*[:：]\s*')
_TAG_PREFIX = re.compile(r'^\s*【[^】]{1,12}】\s*')
_ADDR_RE = re.compile(r'<([^>]+)>')


def norm_subject_key(subject: str) -> str:
    out = str(subject or '').strip()
    for _ in range(20):
        nxt = _RE_PREFIX.sub('', out, count=1)
        nxt = _CN_PREFIX.sub('', nxt, count=1)
        nxt = _TAG_PREFIX.sub('', nxt, count=1)
        if nxt == out:
            break
        out = nxt
    return out.strip() or '(no subject)'


def addr_key(addr: str) -> str:
    s = str(addr or '')
    m = _ADDR_RE.search(s)
    return (m.group(1) if m else s).strip() or '(empty)'


class SearchTimeout(Exception):
    """查询超出时间预算被主动中断（progress_handler 触发 interrupt）"""


class _SlowPath(Exception):
    """这一次查询走不了索引，交回逐行 LIKE（内部信号，不是错误）"""


def is_dedup_key(message_id: str) -> bool:
    """这个 Message-ID 能否用来判断"同一封邮件"：只认邮件自带的 Message-ID。
    解析不出 Message-ID 时按开头内容生成的 auto- 兜底 id 不算——开头相同的
    不同邮件会撞 id，按它去重会把不同的邮件当成重复丢掉"""
    return bool(message_id) and not message_id.startswith('auto-')


class Store:
    """SQLite 邮件存储（线程本地持久连接 + 显式事务）"""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._conns = set()
        self._conns_lock = threading.Lock()
        self._init_schema()

    # ── 连接与事务 ──
    def _conn(self):
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = sqlite3.connect(
                str(self.db_path), timeout=30,
                isolation_level=None,   # autocommit；事务由 transaction() 显式管理
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA busy_timeout=10000')
            conn.execute('PRAGMA cache_size=-16000')
            conn.execute('PRAGMA mmap_size=268435456')
            conn.execute('PRAGMA temp_store=MEMORY')
            self._local.conn = conn
            with self._conns_lock:
                self._conns.add(conn)
        return conn

    @contextmanager
    def transaction(self):
        """显式事务；BEGIN IMMEDIATE 在与其他写者（导入/索引构建）竞争时重试"""
        conn = self._conn()
        deadline = time.time() + 30
        while True:
            try:
                conn.execute('BEGIN IMMEDIATE')
                break
            except sqlite3.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(0.2)
        try:
            yield conn
        except Exception:
            conn.execute('ROLLBACK')
            raise
        else:
            conn.execute('COMMIT')

    def close(self):
        """关闭全部连接（迁移换库时调用；正在被其他线程使用的连接交给 GC）"""
        with self._conns_lock:
            conns, self._conns = list(self._conns), set()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def _time_budget(self, budget_ms):
        """给本线程连接上的查询设时间预算：超时由 progress_handler 中断并转成 SearchTimeout。
        budget_ms 为 None/0 时不设限。连接是线程本地的，不会影响其他线程的查询。"""
        if not budget_ms:
            yield
            return
        conn = self._conn()
        deadline = time.monotonic() + budget_ms / 1000.0
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20000)
        try:
            yield
        except sqlite3.OperationalError as e:
            if 'interrupt' in str(e).lower() or 'interrupted' in str(e).lower():
                raise SearchTimeout(str(e)) from e
            raise
        finally:
            conn.set_progress_handler(None, 0)

    # ── 元信息 ──
    def meta_get(self, key: str) -> Optional[str]:
        r = self._conn().execute(
            'SELECT value FROM schema_meta WHERE key = ?', (key,)).fetchone()
        return r['value'] if r else None

    def meta_set(self, key: str, value: str):
        self._conn().execute(
            'INSERT INTO schema_meta (key, value) VALUES (?, ?) '
            'ON CONFLICT(key) DO UPDATE SET value = excluded.value', (key, value))

    def _init_schema(self):
        conn = self._conn()
        conn.executescript(SCHEMA)
        cols = [r[1] for r in conn.execute('PRAGMA table_info(emails)').fetchall()]
        if 'archive_id' not in cols:
            conn.execute('ALTER TABLE emails ADD COLUMN archive_id INTEGER DEFAULT 0')
            with self.transaction():
                for r in conn.execute(
                    'SELECT DISTINCT source_file FROM emails WHERE archive_id = 0'
                ).fetchall():
                    src = r['source_file']
                    cur = conn.execute(
                        'INSERT INTO archives (name, source_name, source_path, email_total)'
                        ' VALUES (?, ?, NULL, (SELECT COUNT(*) FROM emails WHERE source_file = ?))',
                        (src, src, src),
                    )
                    conn.execute('UPDATE emails SET archive_id = ? WHERE source_file = ?',
                                 (cur.lastrowid, src))
        # 老库补列（列名硬编码，逐一显式执行；避免 f-string 拼 DDL 触发扫描告警）
        if 'norm_subject' not in cols:
            conn.execute('ALTER TABLE emails ADD COLUMN norm_subject TEXT')
        if 'from_key' not in cols:
            conn.execute('ALTER TABLE emails ADD COLUMN from_key TEXT')
        if 'to_key' not in cols:
            conn.execute('ALTER TABLE emails ADD COLUMN to_key TEXT')
        # 分组键索引（列可能在上面刚补，须在 ALTER 之后创建）
        conn.execute('CREATE INDEX IF NOT EXISTS idx_emails_norm_subject ON emails(norm_subject)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_emails_from_key ON emails(from_key)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_emails_to_key ON emails(to_key)')
        # 覆盖索引（统计 / 头字段搜索）：空库同步建（零成本，新装用户从第一封起就走
        # 瘦索引）；已有数据的老库留给后台线程，不在启动路径上扫全表。
        # 必须在上面补完分组键列之后——idx_emails_header 引用了这三列
        if conn.execute('SELECT COUNT(*) FROM emails').fetchone()[0] == 0:
            conn.execute(STATS_INDEX_SQL)
            conn.execute(HEADER_INDEX_SQL)
        # 搜索索引就绪状态：纯 meta 状态机（external content 表的 COUNT(*) 会镜像
        # 内容表行数，不能用行数比对判断索引是否与内容同步）。
        # 首次见到这个库：空库视为就绪（导入走触发器）；非空即老库，待后台重建。
        state = self.meta_get('search_ready')
        if state is None:
            n = conn.execute('SELECT COUNT(*) FROM emails').fetchone()[0]
            state = '1' if n == 0 else '0'
            self.meta_set('search_ready', state)
            if state == '1':
                # 全新空库：此后每封邮件都经触发器进索引，直接视为带重建标记
                self.meta_set('search_rebuilt_by', SEARCH_REBUILD_STAMP)
        if state == '1':
            self._ensure_search_triggers()
        else:
            self._drop_search_triggers()

    def _ensure_search_triggers(self):
        """逐条 execute 创建触发器（executescript 会隐式 COMMIT，不能进显式事务）"""
        for stmt in SEARCH_TRIGGER_STMTS:
            self._conn().execute(stmt)

    # ── 覆盖索引（老库升级时由后台线程构建） ──
    def _has_index(self, name: str) -> bool:
        r = self._conn().execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)).fetchone()
        return r is not None

    def has_stats_index(self) -> bool:
        return self._has_index('idx_emails_stats')

    def header_index_state(self) -> str:
        """头字段索引状态：'ok' / 'missing' / 'stale'（列定义与当前版本不一致，需重建）"""
        if not self._has_index('idx_emails_header'):
            return 'missing'
        cols = tuple(r['name'] for r in
                     self._conn().execute('PRAGMA index_info(idx_emails_header)'))
        return 'ok' if cols == HEADER_INDEX_COLS else 'stale'

    def has_header_index(self) -> bool:
        return self.header_index_state() == 'ok'

    def build_stats_index(self):
        """构建统计覆盖索引。单条 DDL 原子完成（中途退出不留半截索引）；
        构建期间持写锁——WAL 下读不受影响，写操作靠 transaction() 的重试等待。"""
        self._conn().execute(STATS_INDEX_SQL)

    def build_header_index(self):
        """构建头字段覆盖索引。列定义过旧（stale）时先删掉再按当前定义重建；
        原子性与写锁语义同 build_stats_index"""
        conn = self._conn()
        if self.header_index_state() == 'stale':
            conn.execute('DROP INDEX idx_emails_header')
        conn.execute(HEADER_INDEX_SQL)

    def _drop_search_triggers(self):
        conn = self._conn()
        conn.execute('DROP TRIGGER IF EXISTS emails_fts_header_ai')
        conn.execute('DROP TRIGGER IF EXISTS emails_fts_header_ad')
        conn.execute('DROP TRIGGER IF EXISTS emails_fts_header_au')
        conn.execute('DROP TRIGGER IF EXISTS emails_fts_body_ai')
        conn.execute('DROP TRIGGER IF EXISTS emails_fts_body_ad')
        conn.execute('DROP TRIGGER IF EXISTS emails_fts_body_au')

    def search_ready(self) -> bool:
        return self.meta_get('search_ready') == '1'

    def search_stamped(self) -> bool:
        """搜索索引是否带当前版本的重建标记（没有 → 老库，需要后台重建一次）"""
        return self.meta_get('search_rebuilt_by') == SEARCH_REBUILD_STAMP

    def has_legacy_fts(self) -> bool:
        """v2.3.x 的旧全文索引表还在（老库升级完成之前）"""
        return self._conn().execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'emails_fts'"
        ).fetchone() is not None

    def email_count(self) -> int:
        return self._conn().execute('SELECT COUNT(*) FROM emails').fetchone()[0]

    def warm_up(self) -> float:
        """把搜索 / 列表 / 分组要用的瘦结构读一遍，让它们的页进系统缓存——冷启动后的第一次
        搜索不必现读磁盘。必须真读内容：COUNT(*) 走索引时只读最右边一页，等于没读。
        正文索引和含正文的大行太大，不预热，首次用到时按需读。返回用时（毫秒）"""
        t0 = time.perf_counter()
        conn = self._conn()
        if self.has_stats_index():
            conn.execute('SELECT SUM(length(date_iso)) FROM emails INDEXED BY idx_emails_stats').fetchone()
        if self.has_header_index():
            conn.execute('SELECT SUM(length(subject)) FROM emails INDEXED BY idx_emails_header').fetchone()
        # 三个分组键索引（GROUP_IDX）：逐条写死，不拼 SQL 文本
        conn.execute('SELECT SUM(length(norm_subject)) FROM emails INDEXED BY idx_emails_norm_subject').fetchone()
        conn.execute('SELECT SUM(length(from_key)) FROM emails INDEXED BY idx_emails_from_key').fetchone()
        conn.execute('SELECT SUM(length(to_key)) FROM emails INDEXED BY idx_emails_to_key').fetchone()
        if self.search_ready():
            conn.execute('SELECT SUM(length(term)) FROM terms_header').fetchone()
            conn.execute('SELECT SUM(length(term)) FROM terms_body').fetchone()
        return (time.perf_counter() - t0) * 1000

    # ── 搜索索引构建（老库升级时由后台线程分块调用） ──
    def search_build_begin(self):
        with self.transaction():
            conn = self._conn()
            self._drop_search_triggers()
            conn.execute("INSERT INTO emails_fts_header(emails_fts_header) VALUES('delete-all')")
            conn.execute("INSERT INTO emails_fts_body(emails_fts_body) VALUES('delete-all')")
            self.meta_set('search_last_id', '0')
            self.meta_set('search_ready', '0')

    def search_build_chunk(self, batch: int = 300):
        """构建一批，返回 (是否完成, 已处理到的最大 id)"""
        conn = self._conn()
        last = int(self.meta_get('search_last_id') or 0)
        top_r = conn.execute(
            'SELECT MAX(id) AS top FROM (SELECT id FROM emails WHERE id > ? '
            'ORDER BY id LIMIT ?)', (last, batch)).fetchone()
        top = top_r['top'] if top_r and top_r['top'] is not None else None
        if top is None:
            return True, last
        with self.transaction():
            self._index_range(last, top)
            self.meta_set('search_last_id', str(top))
        return False, top

    def _index_range(self, last: int, top: int):
        """把 (last, top] 这一段邮件写进两个索引（值补两个空格，与触发器一致）"""
        conn = self._conn()
        conn.execute(
            'INSERT INTO emails_fts_header(rowid, subject, from_addr, to_addr) '
            "SELECT id, COALESCE(subject, '') || '  ', COALESCE(from_addr, '') || '  ', "
            "COALESCE(to_addr, '') || '  ' FROM emails WHERE id > ? AND id <= ?",
            (last, top))
        conn.execute(
            'INSERT INTO emails_fts_body(rowid, body_text, body_md) '
            "SELECT id, COALESCE(body_text, '') || '  ', COALESCE(body_md, '') || '  ' "
            'FROM emails WHERE id > ? AND id <= ?',
            (last, top))

    def search_build_finish(self):
        """词项表、触发器、就绪标记、重建标记在同一事务里完成：任一时刻"就绪"都意味着
        增删改有触发器同步、词项表是全的；"带标记"都意味着这套索引经过完整重建"""
        conn = self._conn()
        with self.transaction():
            # 最后一批与挂触发器之间插进来的邮件（导入与后台重建并发时）：在这里补进索引
            last = int(self.meta_get('search_last_id') or 0)
            top = conn.execute('SELECT MAX(id) FROM emails').fetchone()[0]
            if top and top > last:
                self._index_range(last, top)
            conn.execute("INSERT INTO emails_fts_header(emails_fts_header) VALUES('optimize')")
            conn.execute("INSERT INTO emails_fts_body(emails_fts_body) VALUES('optimize')")
            # 词项表直接从两个索引的词表一次性导出（导出的词与索引里的折叠规则天然一致）
            conn.execute('DELETE FROM terms_header')
            conn.execute('DELETE FROM terms_body')
            conn.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_vox_header '
                         'USING fts5vocab(main, emails_fts_header, row)')
            conn.execute('INSERT OR IGNORE INTO terms_header SELECT term FROM temp.search_vox_header')
            conn.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_vox_body '
                         'USING fts5vocab(main, emails_fts_body, row)')
            conn.execute('INSERT OR IGNORE INTO terms_body SELECT term FROM temp.search_vox_body')
            conn.execute('DROP TABLE IF EXISTS temp.search_vox_header')
            conn.execute('DROP TABLE IF EXISTS temp.search_vox_body')
            self._ensure_search_triggers()
            self.meta_set('search_ready', '1')
            self.meta_set('search_rebuilt_by', SEARCH_REBUILD_STAMP)
            conn.execute("DELETE FROM schema_meta WHERE key = 'search_last_id'")

    def search_retire_legacy(self):
        """新索引通过自检后，清掉 v2.3.x 的旧全文索引和它的触发器，并把旧的就绪标记置回
        "未就绪"——万一以后装回旧版本，旧版本会自己重建它的索引，不会把空索引当成现成的用"""
        conn = self._conn()
        with self.transaction():
            conn.execute('DROP TRIGGER IF EXISTS emails_fts_ai')
            conn.execute('DROP TRIGGER IF EXISTS emails_fts_ad')
            conn.execute('DROP TRIGGER IF EXISTS emails_fts_au')
            conn.execute('DROP TABLE IF EXISTS emails_fts')
            self.meta_set('fts_ready', '0')
            conn.execute("DELETE FROM schema_meta WHERE key IN ('fts_last_id', 'fts_rebuilt_by')")

    def search_probe(self, ids=None, sample: int = SEARCH_PROBE_SAMPLE) -> list:
        """抽样核对两个索引与两张词项表是否与内容一致，返回核对不上的邮件 id。
        FTS5 自带的 integrity-check 只查索引内部结构、不与内容表比对，发现不了"结构合法但
        少了条目"的不完整，所以用抽样探测：每封邮件从头字段和正文里各取一个三元组，看
        索引能否按"词 + 行号"命中、词项表里有没有这个词（词项表缺词，一两个字的搜索会漏）。
        给 ids 时只核对这些邮件（重建后复查用）；否则随机抽 sample 封，跳过已知的误报名单。"""
        conn = self._conn()
        if ids is None:
            skip = set(json.loads(self.meta_get('fts_probe_skip') or '[]'))
            ids = [r[0] for r in conn.execute(
                'SELECT id FROM emails ORDER BY RANDOM() LIMIT ?', (sample + len(skip),))]
            ids = [i for i in ids if i not in skip][:sample]
        bad = []
        for rid in ids:
            row = conn.execute(
                'SELECT subject, from_addr, to_addr, substr(body_text, 1, 400), substr(body_md, 1, 400) '
                'FROM emails WHERE id=?', (rid,)).fetchone()
            if not row:
                continue
            probes = []
            for texts, fts, terms in (((row[0], row[1], row[2]), 'emails_fts_header', 'terms_header'),
                                      ((row[3], row[4]), 'emails_fts_body', 'terms_body')):
                joined = ' '.join(v for v in texts if v)
                m = _PROBE_ASCII.search(joined) or _PROBE_CJK.search(joined)
                if m:
                    probes.append((fts, terms, m.group(0)[:3].lower()))
            for fts, terms, tri in probes:
                if not conn.execute(f'SELECT 1 FROM {fts} WHERE {fts} MATCH ? AND rowid = ?',
                                    ('"' + tri.replace('"', '""') + '"', rid)).fetchone() or \
                   not conn.execute(f'SELECT 1 FROM {terms} WHERE term = ?', (tri,)).fetchone():
                    bad.append(rid)
                    break
        return bad

    def probe_skip_add(self, ids):
        """把"从零重建后仍核对不上"的邮件 id 记入跳过名单：继续重建也无济于事，
        记下来避免每次启动都误触发重建（名单只保留最近 200 个）"""
        cur = sorted(set(json.loads(self.meta_get('fts_probe_skip') or '[]')) | set(ids))
        self.meta_set('fts_probe_skip', json.dumps(cur[-200:]))

    def backfill_norm_keys(self, batch: int = 500) -> int:
        """为老库回填分组键列，返回本批处理行数（0 表示完成）"""
        conn = self._conn()
        rows = conn.execute(
            'SELECT id, subject, from_addr, to_addr FROM emails '
            'WHERE norm_subject IS NULL LIMIT ?', (batch,)).fetchall()
        if not rows:
            return 0
        payload = [
            (norm_subject_key(r['subject']), addr_key(r['from_addr']),
             addr_key(r['to_addr']), r['id'])
            for r in rows
        ]
        with self.transaction():
            conn.executemany(
                'UPDATE emails SET norm_subject=?, from_key=?, to_key=? WHERE id=?',
                payload)
        return len(rows)

    # ── 搜索 ──
    # scope 决定搜哪些列：
    #   header: 仅主题/发件人/收件人
    #   auto  : 头字段 + 正文
    #   deep  : 同 auto（v2.3.x 的"回车搜到底"，留给外部调用方；界面已不再区分）
    # 索引就绪时一律走两个三元组索引：命中 id 先写进本连接的临时表，计数和取页再基于它。
    # 索引没就绪时（老库升级中，或重建失败）退回逐行 LIKE，功能不缺、只是慢。
    # 带 budget_ms 时用 progress_handler 做时间预算，超时抛 SearchTimeout。
    def _scratch(self):
        """本线程连接上的临时辅助表（惰性创建，连接关闭即消失）：
        temp.search_fold：三列三元组表（无内容）。(a) 让分词器自己给短查询做折叠（见 _folded_prefix）；
          (b) 导入时取新邮件的三元组去刷新词项表（见 _add_terms）。用之前先清空（'delete-all'）
        temp.search_fold_vox：它的词表；temp.search_hit：当前这一次搜索的命中 id"""
        conn = self._conn()
        # 标记认连接不认线程：close() 之后同一线程重开的连接上没有这些表。
        # search_fold 用无内容表（content=''）：只分词、不存值——导入时每封邮件都要把正文放进去
        # 分一遍词，带内容的表会把正文再存一份，慢一倍
        if getattr(self._local, 'search_conn', None) is conn:
            return conn
        conn.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_fold '
                     "USING fts5(a, b, c, content='', tokenize='trigram')")
        conn.execute('CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_fold_vox '
                     'USING fts5vocab(temp, search_fold, row)')
        conn.execute('CREATE TEMP TABLE IF NOT EXISTS search_hit(id INTEGER PRIMARY KEY)')
        self._local.search_conn = conn
        return conn

    @staticmethod
    def _search_term(search: str) -> str:
        """去掉首尾空白。URL 解码可能带来落单的代理字符，SQLite 存不下，换成问号（结果为空即可）"""
        s = (search or '').strip()
        return s.encode('utf-8', 'replace').decode('utf-8')

    def _folded_prefix(self, s: str):
        """一两个字的查询，按索引分词器自己的规则折叠后的前缀。三元组索引默认不区分
        大小写，它的折叠规则与 Python 的 lower() 在个别非英文字母上不一样，所以不自己算，
        而是让分词器给："字 + 两个空格"的第一个三元组，就是它折叠后的样子。"""
        try:
            conn = self._scratch()
            conn.execute("INSERT INTO temp.search_fold(search_fold) VALUES('delete-all')")
            conn.execute('INSERT INTO temp.search_fold(rowid, a) VALUES (1, ?)', (s + '  ',))
            terms = [r[0] for r in conn.execute('SELECT term FROM temp.search_fold_vox')]
        except sqlite3.Error as e:
            if _is_interrupt(e):
                raise SearchTimeout(str(e)) from e
            return None
        if not terms:
            return None
        if len(s) == 1:
            return terms[0][:1]
        # 两个字符时有两个三元组："字1字2空"和"字2空空"；要的是第二个字符不是空格的那个
        for t in terms:
            if len(t) == 3 and t[1] != ' ' and t[2] == ' ':
                return t[:2]
        return None

    def _match_for(self, s: str, header: bool):
        """s 在一个索引上的 MATCH 表达式：≥3 个字符直接短语匹配；1~2 个字符先按前缀范围
        从词项表列出所有以它开头的三元组再做 OR。没有可用的三元组返回 None（必然无命中）"""
        if len(s) >= 3:
            return '"' + s.replace('"', '""') + '"'
        prefix = self._folded_prefix(s)
        if not prefix:
            return None
        hi = _next_key(prefix)
        table = 'terms_header' if header else 'terms_body'
        bound = ' AND term < ?' if hi else ''
        rows = self._conn().execute(f'SELECT term FROM {table} WHERE term >= ?{bound}',
                                    (prefix, hi) if hi else (prefix,))
        expr = ' OR '.join('"' + t.replace('"', '""') + '"' for (t,) in rows)
        if '\x00' in expr:
            # 范围里有带空字符的三元组，而 MATCH 表达式一遇到空字符就被截断——
            # 这一次走不了索引，交回慢路径，结果才完整
            raise _SlowPath()
        return expr or None

    def _search_hits(self, s: str, header: bool, body: bool) -> bool:
        """把一次搜索的命中 id 写进 temp.search_hit。返回 False = 索引没就绪或这次查询走不了
        索引，调用方走慢路径（搜索不能因为索引出问题就不可用）"""
        if not (s and self.search_ready()):
            return False
        if '\x00' in s:
            # 含空字符的查询写不进 MATCH 表达式（表达式按空字符截断）
            return False
        try:
            conn = self._scratch()
            conn.execute('DELETE FROM temp.search_hit')
            if header:
                expr = self._match_for(s, header=True)
                if expr:
                    conn.execute('INSERT OR IGNORE INTO temp.search_hit(rowid) '
                                 'SELECT rowid FROM emails_fts_header WHERE emails_fts_header MATCH ?',
                                 (expr,))
            if body:
                expr = self._match_for(s, header=False)
                if expr:
                    conn.execute('INSERT OR IGNORE INTO temp.search_hit(rowid) '
                                 'SELECT rowid FROM emails_fts_body WHERE emails_fts_body MATCH ?',
                                 (expr,))
            return True
        except (_SlowPath, sqlite3.Error) as e:
            if isinstance(e, sqlite3.Error):
                if _is_interrupt(e):
                    raise SearchTimeout(str(e)) from e
                traceback.print_exc()
            return False

    def _hit_queries(self, source_file: str, archive_id: int, order_clause: str):
        """基于命中表的计数/取页语句，返回 (计数 SQL, 计数参数, 取页 SQL, 取页参数)。
        取页强制走日期打头的覆盖索引、按它的顺序扫：命中即取，够一页就停，全程不读含
        正文的大行——冷缓存下也只读得到这点索引；按存档的计数走统计覆盖索引。
        覆盖索引还没建好、或按源文件筛选时，退回"命中表连接大表"。"""
        covered = self.has_header_index() and not source_file
        if archive_id:
            if covered and self.has_stats_index():
                count = ('SELECT COUNT(*) FROM emails INDEXED BY idx_emails_stats '
                         'WHERE archive_id = ? AND id IN (SELECT id FROM temp.search_hit)')
            else:
                count = 'SELECT COUNT(*) FROM temp.search_hit h JOIN emails t ON t.id = h.id WHERE t.archive_id = ?'
            cargs, cond, cvals, tcol = (archive_id,), ' AND archive_id = ?', (archive_id,), 't.'
        elif source_file:
            count = 'SELECT COUNT(*) FROM temp.search_hit h JOIN emails t ON t.id = h.id WHERE t.source_file = ?'
            cargs, cond, cvals, tcol = (source_file,), ' WHERE t.source_file = ?', (source_file,), 't.'
        else:
            count = 'SELECT COUNT(*) FROM temp.search_hit'
            cargs, cond, cvals, tcol = (), '', (), ''
        if covered:
            page = (f'SELECT {LIST_COLS} FROM emails INDEXED BY idx_emails_header '
                    f'WHERE id IN (SELECT id FROM temp.search_hit){cond} '
                    f'ORDER BY {order_clause} LIMIT ? OFFSET ?')
        else:
            page = (f'SELECT {LIST_COLS} FROM temp.search_hit h JOIN emails t ON t.id = h.id'
                    f'{cond} ORDER BY {tcol}{order_clause} LIMIT ? OFFSET ?')
        return count, cargs, page, cvals

    def _search_cond(self, search: str, scope: str = 'auto'):
        """慢路径（索引没就绪时）的条件：头字段 LIKE，auto/deep 再加正文 LIKE。返回 (条件 SQL, 参数)。"""
        s = self._search_term(search)
        if not s:
            return '', []
        like = f'%{s}%'
        header = '(subject LIKE ? OR from_addr LIKE ? OR to_addr LIKE ?)'
        args = [like, like, like]
        if scope == 'header':
            return f'({header})', args
        cond = f'({header} OR body_text LIKE ? OR body_md LIKE ?)'
        args.extend([like, like])
        return cond, args

    def _header_hint(self, search_scope: str) -> str:
        """头字段 LIKE 强制走覆盖索引（存在时）。规划器对"按存档"查询会选"存档索引 + 回表
        读含正文的大行"，冷缓存下回表是主要开销；索引以日期打头，强制后分页句仍可按
        索引顺序提前终止。索引尚在后台构建时返回空串，走原查询路径。"""
        if search_scope == 'header' and self._has_index('idx_emails_header'):
            return 'INDEXED BY idx_emails_header '
        return ''

    @staticmethod
    def _pad(value) -> str:
        """索引值的统一形态：空值当空串，末尾补两个空格（必须与触发器里的写法一致）"""
        return (value or '') + '  '

    def _add_terms(self, mail):
        """把一封新邮件的三元组并入两张词项表（与插入同一事务）。做法：各列的值（同样
        补两个空格）放进本连接的临时三元组表，从它的词表读出三元组再并入。
        删除邮件不清词项：残留的词项匹配不到任何行，不会造成误命中，下次全量重建时清掉。"""
        conn = self._scratch()
        # 头字段一次、正文一次；表名写死，不拼 SQL 文本
        conn.execute("INSERT INTO temp.search_fold(search_fold) VALUES('delete-all')")
        conn.execute('INSERT INTO temp.search_fold(rowid, a, b, c) VALUES (1, ?, ?, ?)',
                     (self._pad(mail.subject), self._pad(mail.from_), self._pad(mail.to)))
        conn.execute('INSERT OR IGNORE INTO terms_header SELECT term FROM temp.search_fold_vox')
        conn.execute("INSERT INTO temp.search_fold(search_fold) VALUES('delete-all')")
        conn.execute('INSERT INTO temp.search_fold(rowid, a, b, c) VALUES (1, ?, ?, ?)',
                     (self._pad(mail.body_text), self._pad(mail.body_md), None))
        conn.execute('INSERT OR IGNORE INTO terms_body SELECT term FROM temp.search_fold_vox')

    # ── 存档管理 ──
    def insert_archive(self, name, source_name, source_path, total_size, export_dir):
        """登记一个存档；同 source_path 已存在则复用（更新信息）"""
        with self.transaction():
            row = self._conn().execute(
                'SELECT id FROM archives WHERE source_path = ?', (source_path,)
            ).fetchone()
            if row:
                self._conn().execute(
                    'UPDATE archives SET name=?, total_size=?, export_dir=? WHERE id=?',
                    (name, total_size, export_dir, row['id']),
                )
                return row['id']
            cur = self._conn().execute(
                'INSERT INTO archives (name, source_name, source_path, total_size, export_dir)'
                ' VALUES (?, ?, ?, ?, ?)',
                (name, source_name, source_path, total_size, export_dir),
            )
            return cur.lastrowid

    def update_archive_counts(self, archive_id, skipped):
        """更新存档的邮件数与本次导入跳过的重复数。邮件数取库内实际登记数——
        同一存档重复导入是累加的，记"本次导入数"会把存档邮件数覆盖成一个偏小的值"""
        with self.transaction():
            self._conn().execute(
                'UPDATE archives SET email_total='
                '(SELECT COUNT(*) FROM emails WHERE archive_id = archives.id), skipped=? '
                'WHERE id=?', (skipped, archive_id))

    def list_archives(self):
        rows = self._conn().execute('''
            SELECT a.*,
                   (SELECT COUNT(*) FROM emails e WHERE e.archive_id = a.id) AS email_count
            FROM archives a ORDER BY a.created_at DESC, a.id DESC
        ''').fetchall()
        return [dict(r) for r in rows]

    def get_archive(self, archive_id):
        r = self._conn().execute('SELECT * FROM archives WHERE id = ?',
                                 (archive_id,)).fetchone()
        return dict(r) if r else None

    def get_mails_by_ids(self, ids):
        """按 id 列表取邮件的文件登记信息（保序；含所属存档导出目录）"""
        if not ids:
            return []
        marks = ','.join('?' * len(ids))
        rows = self._conn().execute(
            f'SELECT e.id, e.md_file, e.attachment_files, e.archive_id, '
            f'a.export_dir FROM emails e LEFT JOIN archives a ON a.id = e.archive_id '
            f'WHERE e.id IN ({marks})', list(ids)).fetchall()
        by_id = {}
        for r in rows:
            d = dict(r)
            d['attachment_files'] = json.loads(d['attachment_files'] or '[]')
            by_id[r['id']] = d
        return [by_id[i] for i in ids if i in by_id]

    def delete_mails(self, ids):
        """按 id 列表删除邮件记录（FTS 由触发器同步）"""
        if not ids:
            return 0
        marks = ','.join('?' * len(ids))
        with self.transaction():
            cur = self._conn().execute(f'DELETE FROM emails WHERE id IN ({marks})', list(ids))
            return cur.rowcount

    def find_mails(self, archive_id=0, sender='', subject='',
                   date_from='', date_to='', min_mb=None, max_mb=None, limit=500):
        """按条件筛选邮件（条件之间 AND；头字段匹配，不搜正文；大小按源邮件体积，单位 MB）"""
        conds, args = [], []
        if archive_id:
            conds.append('archive_id = ?')
            args.append(archive_id)
        if sender:
            conds.append('from_addr LIKE ?')
            args.append(f'%{sender}%')
        if subject:
            conds.append('subject LIKE ?')
            args.append(f'%{subject}%')
        if date_from:
            conds.append('date_iso >= ?')
            args.append(date_from)
        if date_to:
            conds.append('date_iso <= ?')
            args.append(date_to + 'T23:59:59' if len(date_to) == 10 else date_to)
        if min_mb is not None:
            conds.append('raw_size >= ?')
            args.append(int(min_mb * 1024 * 1024))
        if max_mb is not None:
            conds.append('raw_size <= ?')
            args.append(int(max_mb * 1024 * 1024))
        where = ' AND '.join(conds) if conds else '1=1'
        rows = self._conn().execute(
            f'SELECT {CLEAN_COLS} FROM emails WHERE {where} '
            'ORDER BY date_iso DESC LIMIT ?',
            (*args, limit),
        ).fetchall()
        return [self._row_to_cleanup_row(r) for r in rows]

    def get_archive_by_path(self, source_path):
        r = self._conn().execute('SELECT * FROM archives WHERE source_path = ?',
                                 (source_path,)).fetchone()
        return dict(r) if r else None

    def delete_archive(self, archive_id):
        """删除存档：先返回其邮件的导出文件所在目录集合，再清数据"""
        arc = self._conn().execute('SELECT export_dir FROM archives WHERE id = ?',
                                   (archive_id,)).fetchone()
        with self.transaction():
            self._conn().execute('DELETE FROM emails WHERE archive_id = ?', (archive_id,))
            self._conn().execute('DELETE FROM archives WHERE id = ?', (archive_id,))
        return arc['export_dir'] if arc else None

    def known_message_ids(self):
        """全局 Message-ID 集合（跨存档去重用）。

        只收邮件自带的 Message-ID（见 is_dedup_key），不限定尖括号格式：Foxmail 自己
        生成的 `tencent_xxx@qq.com` 这类不带尖括号的也是真实 Message-ID，旧实现只认
        `<…>`，同一封邮件换个存档再导一遍就会重复入库。"""
        return {r['message_id'] for r in self._conn().execute(
            "SELECT message_id FROM emails WHERE message_id IS NOT NULL AND message_id <> ''"
        ).fetchall() if is_dedup_key(r['message_id'])}

    def clear_source(self, source_file: str):
        """清除某源文件的所有已索引邮件（重新解析前调用；FTS 由触发器同步）"""
        with self.transaction():
            self._conn().execute('DELETE FROM emails WHERE source_file = ?', (source_file,))

    def insert_mail(self, source_file: str, mail, rel_attachments: list, md_file: str,
                    archive_id: int = 0):
        """插入一封邮件（mail 为 Mail 对象）。事务由调用方（导入按文件粒度）管理。"""
        att_names = [a.filename for a in mail.attachments]
        att_files = rel_attachments
        cur = self._conn().execute(INSERT_SQL, (
            archive_id, source_file, mail.index, mail.message_id, mail.subject,
            mail.from_, mail.to, mail.cc, mail.date_iso, mail.date,
            int(mail.has_attachments), len(mail.attachments),
            json.dumps(att_files, ensure_ascii=False),
            json.dumps(att_names, ensure_ascii=False),
            mail.body_text, mail.body_html, mail.body_md, md_file,
            mail.offset, mail.raw_size, mail.parse_error,
            norm_subject_key(mail.subject), addr_key(mail.from_), addr_key(mail.to),
        ))
        if self.search_ready():
            # 触发器只管索引；词项表要在这里跟上，否则一两个字的搜索找不到这封邮件的三元组
            self._add_terms(mail)
        return cur.lastrowid

    def manifest_entries(self, archive_id: int) -> list:
        """按库里的登记信息生成某个存档的 manifest 条目（与导入时 export_mail 产出的
        条目同构）。重复导入是累加的，清单必须以库为准才是完整的。
        attachment_files 列里附件在前、内嵌图在后，按 attachment_count 切开还原两个字段。"""
        rows = self._conn().execute(
            'SELECT mail_index, message_id, subject, from_addr, to_addr, cc_addr, '
            'date_iso, date_text, has_attachments, attachment_count, attachment_files, '
            'md_file, source_offset, raw_size, parse_error '
            'FROM emails WHERE archive_id = ? ORDER BY mail_index, id', (archive_id,)).fetchall()
        out = []
        for r in rows:
            files = json.loads(r['attachment_files'] or '[]')
            n = r['attachment_count'] or 0
            md_name = r['md_file'] or ''
            out.append({
                'index': r['mail_index'],
                'message_id': r['message_id'],
                'subject': r['subject'],
                'from': r['from_addr'] or '',
                'to': r['to_addr'] or '',
                'cc': r['cc_addr'] or '',
                'date': r['date_iso'] or r['date_text'] or '',
                'has_attachments': bool(r['has_attachments']),
                'attachment_count': n,
                'attachment_files': files[:n],
                'inline_files': files[n:],
                'md_file': md_name,
                'text_file': f'plaintext/{Path(md_name).name[:-3]}.txt' if md_name else '',
                'source_offset': r['source_offset'],
                'raw_size': r['raw_size'],
                'parse_error': r['parse_error'],
            })
        return out

    # ── 列表 / 搜索 / 分组 ──
    def _scope_cond(self, source_file: str, archive_id: int):
        if archive_id:
            return 'archive_id = ?', [archive_id]
        if source_file:
            return 'source_file = ?', [source_file]
        return '1=1', []

    def list_mails(self, source_file: str = '', archive_id: int = 0, page: int = 1,
                   per_page: int = 50, search: str = '', order: str = 'date_desc',
                   group: str = '', search_scope: str = 'auto',
                   budget_ms: int = 0) -> dict:
        """分页列表 / 分组头列表；archive_id>0 时按存档过滤。

        search_scope: header（仅头字段）/ auto（头字段+正文）/ deep（同 auto）
        budget_ms: 时间预算，超时抛 SearchTimeout
        """
        if group in GROUP_COL:
            return self._list_groups(source_file, archive_id, search, group, search_scope,
                                     budget_ms)
        offset = (page - 1) * per_page
        order_clause = ORDER_CLAUSE.get(order, 'date_iso DESC')
        s = self._search_term(search)
        scope, sargs = self._scope_cond(source_file, archive_id)
        conn = self._conn()
        with self._time_budget(budget_ms):
            if s and self._search_hits(s, header=True, body=(search_scope != 'header')):
                count_sql, cargs, page_sql, pargs = self._hit_queries(
                    source_file, archive_id, order_clause)
                total = conn.execute(count_sql, cargs).fetchone()[0]
                # 没有命中（或翻过了末页）就不取页：取页要把覆盖索引扫到底才知道一页也凑不出
                rows = [] if total <= offset else conn.execute(
                    page_sql, (*pargs, per_page, offset)).fetchall()
            else:
                # 索引没就绪：逐行 LIKE
                search_cond, cargs = self._search_cond(s, search_scope)
                where = f'{scope} AND {search_cond}' if search_cond else scope
                args = (*sargs, *cargs)
                # 仅在有搜索词时强制走头字段索引；无搜索的普通列表保持规划器默认选择
                hint = self._header_hint(search_scope) if search_cond else ''
                total = conn.execute(
                    f'SELECT COUNT(*) FROM emails {hint}WHERE {where}', args).fetchone()[0]
                rows = conn.execute(
                    f'SELECT {LIST_COLS} FROM emails {hint}WHERE {where} '
                    f'ORDER BY {order_clause} LIMIT ? OFFSET ?',
                    (*args, per_page, offset),
                ).fetchall()
        return {
            'total': total,
            'page': page,
            'per_page': per_page,
            'scope': search_scope,
            'items': [self._row_to_list_item(r) for r in rows],
        }

    def _list_groups(self, source_file, archive_id, search,
                     group, search_scope: str = 'auto', budget_ms: int = 0) -> dict:
        """分组头。按来源分三种写法，前两种都不读含正文的大行：
        有搜索词且索引就绪 → 命中表 ∩ 覆盖索引（分组列都在这个索引里）；
        无搜索词 → 按存档走覆盖索引、全部存档走分组列自己的索引；按分组列本身分组
        （索引里天然有序，不用再排序；NULL 归为空字符串一组，与原来 COALESCE 的结果一致）；
        索引没就绪 / 按源文件筛选 → 原来的扫表写法。"""
        gcol = GROUP_COL[group]
        gexpr = f'COALESCE({gcol}, \'\')'
        conn = self._conn()
        s = self._search_term(search)
        scope, sargs = self._scope_cond(source_file, archive_id)
        with self._time_budget(budget_ms):
            if s and self._search_hits(s, header=True, body=(search_scope != 'header')):
                if self.has_header_index() and not source_file:
                    cond, args = (' AND archive_id = ?', (archive_id,)) if archive_id else ('', ())
                    rows = conn.execute(
                        f'SELECT {gexpr} AS key, COUNT(*) AS n FROM emails INDEXED BY idx_emails_header '
                        f'WHERE id IN (SELECT id FROM temp.search_hit){cond} '
                        f'GROUP BY {gexpr} ORDER BY n DESC, key ASC', args).fetchall()
                else:
                    cond, args = (' WHERE t.archive_id = ?', (archive_id,)) if archive_id else (
                        (' WHERE t.source_file = ?', (source_file,)) if source_file else ('', ()))
                    rows = conn.execute(
                        f'SELECT {gexpr} AS key, COUNT(*) AS n FROM temp.search_hit h '
                        f'JOIN emails t ON t.id = h.id{cond} '
                        f'GROUP BY {gexpr} ORDER BY n DESC, key ASC', args).fetchall()
            elif s:
                search_cond, cargs = self._search_cond(s, search_scope)
                where = f'{scope} AND {search_cond}' if search_cond else scope
                hint = self._header_hint(search_scope)
                rows = conn.execute(
                    f'SELECT {gexpr} AS key, COUNT(*) AS n FROM emails {hint}WHERE {where} '
                    f'GROUP BY {gexpr} ORDER BY n DESC, key ASC',
                    (*sargs, *cargs),
                ).fetchall()
            elif not source_file and (not archive_id or self.has_header_index()):
                if archive_id:
                    rows = conn.execute(
                        f'SELECT {gcol} AS key, COUNT(*) AS n FROM emails INDEXED BY idx_emails_header '
                        f'WHERE archive_id = ? GROUP BY {gcol} ORDER BY n DESC, key ASC',
                        (archive_id,)).fetchall()
                else:
                    rows = conn.execute(
                        f'SELECT {gcol} AS key, COUNT(*) AS n FROM emails INDEXED BY {GROUP_IDX[group]} '
                        f'GROUP BY {gcol} ORDER BY n DESC, key ASC').fetchall()
            else:
                rows = conn.execute(
                    f'SELECT {gexpr} AS key, COUNT(*) AS n FROM emails WHERE {scope} '
                    f'GROUP BY {gexpr} ORDER BY n DESC, key ASC', sargs).fetchall()
        return {
            'total': sum(r['n'] for r in rows),
            'group': group,
            'scope': search_scope,
            'groups': [{'key': r['key'] or '', 'count': r['n']} for r in rows],
        }

    def list_group_members(self, group: str, key: str, source_file: str = '',
                           archive_id: int = 0, search: str = '', page: int = 1,
                           per_page: int = 2000, order: str = 'date_desc',
                           search_scope: str = 'header', budget_ms: int = 0) -> dict:
        """拉取某个分组内的邮件（只要列表列），供点开分组时加载。
        search_scope 默认只搜头字段（留给旧调用方）；界面有搜索词时会明确要求头字段 + 正文，
        与分组头同一口径，成员过滤的结果才和分组数量对得上。
        覆盖索引可用时沿它按日期顺序扫、够一页就停，全程不读含正文的大行。"""
        gcol = GROUP_COL.get(group)
        if not gcol:
            raise ValueError(f'未知分组字段: {group}')
        offset = (page - 1) * per_page
        order_clause = ORDER_CLAUSE.get(order, 'date_iso DESC')
        s = self._search_term(search)
        scope, sargs = self._scope_cond(source_file, archive_id)
        conn = self._conn()
        covered = self.has_header_index() and not source_file
        with self._time_budget(budget_ms):
            if s and self._search_hits(s, header=True, body=(search_scope != 'header')):
                if covered:
                    cond, args = (' AND archive_id = ?', (archive_id,)) if archive_id else ('', ())
                    base = (f'FROM emails INDEXED BY idx_emails_header '
                            f'WHERE id IN (SELECT id FROM temp.search_hit){cond} '
                            f"AND ({gcol} = ? OR ({gcol} IS NULL AND ? = ''))")
                    cols, order = LIST_COLS, order_clause
                else:
                    cond, args = (' WHERE t.archive_id = ?', (archive_id,)) if archive_id else (
                        (' WHERE t.source_file = ?', (source_file,)) if source_file else ('', ()))
                    base = (f'FROM temp.search_hit h JOIN emails t ON t.id = h.id{cond} '
                            f"AND (t.{gcol} = ? OR (t.{gcol} IS NULL AND ? = ''))")
                    cols = ', '.join('t.' + c.strip() for c in LIST_COLS.split(','))
                    order = 't.' + order_clause
                cargs = (*args, key, key)
                total = conn.execute(f'SELECT COUNT(*) {base}', cargs).fetchone()[0]
                rows = [] if total <= offset else conn.execute(
                    f'SELECT {cols} {base} ORDER BY {order} LIMIT ? OFFSET ?',
                    (*cargs, per_page, offset)).fetchall()
            elif s:
                gexpr = f'COALESCE({gcol}, \'\')'
                search_cond, cargs = self._search_cond(s, search_scope)
                where = f'{scope} AND {search_cond} AND {gexpr} = ?'
                args = (*sargs, *cargs, key)
                hint = self._header_hint(search_scope)
                total = conn.execute(
                    f'SELECT COUNT(*) FROM emails {hint}WHERE {where}', args).fetchone()[0]
                rows = conn.execute(
                    f'SELECT {LIST_COLS} FROM emails {hint}WHERE {where} '
                    f'ORDER BY {order_clause} LIMIT ? OFFSET ?',
                    (*args, per_page, offset),
                ).fetchall()
            elif covered:
                cond, args = ('archive_id = ? AND ', (archive_id,)) if archive_id else ('', ())
                base = (f'FROM emails INDEXED BY idx_emails_header '
                        f"WHERE {cond}({gcol} = ? OR ({gcol} IS NULL AND ? = ''))")
                cargs = (*args, key, key)
                total = conn.execute(f'SELECT COUNT(*) {base}', cargs).fetchone()[0]
                rows = conn.execute(f'SELECT {LIST_COLS} {base} ORDER BY {order_clause} LIMIT ? OFFSET ?',
                                    (*cargs, per_page, offset)).fetchall()
            else:
                gexpr = f'COALESCE({gcol}, \'\')'
                where = f'{scope} AND {gexpr} = ?'
                args = (*sargs, key)
                total = conn.execute(
                    f'SELECT COUNT(*) FROM emails WHERE {where}', args).fetchone()[0]
                rows = conn.execute(
                    f'SELECT {LIST_COLS} FROM emails WHERE {where} '
                    f'ORDER BY {order_clause} LIMIT ? OFFSET ?',
                    (*args, per_page, offset),
                ).fetchall()
        return {
            'total': total,
            'page': page,
            'per_page': per_page,
            'items': [self._row_to_list_item(r) for r in rows],
        }

    def get_mail(self, mail_id: int) -> Optional[dict]:
        """获取单封邮件详情（含正文）"""
        r = self._conn().execute('SELECT * FROM emails WHERE id = ?', (mail_id,)).fetchone()
        return self._row_to_detail(r) if r else None

    def get_mail_attachment_view(self, mail_id: int) -> Optional[dict]:
        """附件/下载专用轻量查询：不读正文列，直取所属存档导出目录"""
        r = self._conn().execute(
            'SELECT e.id, e.subject, e.attachment_files, e.attachment_names, '
            'e.md_file, a.export_dir FROM emails e '
            'LEFT JOIN archives a ON a.id = e.archive_id '
            'WHERE e.id = ?', (mail_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d['attachment_files'] = json.loads(d['attachment_files'] or '[]')
        d['attachment_names'] = json.loads(d['attachment_names'] or '[]')
        return d

    def stats(self, source_file: str = '', archive_id: int = 0) -> dict:
        """统计信息；archive_id>0 时按存档过滤。
        idx_emails_stats 覆盖索引让聚合只扫瘦索引（~1MB，实测 2300ms→1ms），
        不触碰 1.4GB 正文列；规划器会自动选用，无需 INDEXED BY 强制。"""
        scope, sargs = self._scope_cond(source_file, archive_id)
        conn = self._conn()
        r = conn.execute(
            f'SELECT COUNT(*) as total, '
            'SUM(has_attachments) as with_att, '
            'SUM(attachment_count) as att_count, '
            'SUM(raw_size) as total_size '
            f'FROM emails WHERE {scope}', sargs
        ).fetchone()
        date_r = conn.execute(
            f'SELECT MIN(date_iso) as min_date, MAX(date_iso) as max_date '
            f'FROM emails WHERE {scope}', sargs
        ).fetchone()
        return {
            'total': r['total'] or 0,
            'with_attachments': r['with_att'] or 0,
            'attachment_count': r['att_count'] or 0,
            'total_size': r['total_size'] or 0,
            'min_date': date_r['min_date'],
            'max_date': date_r['max_date'],
        }

    def list_sources(self) -> list:
        """已解析的源文件列表"""
        rows = self._conn().execute(
            'SELECT DISTINCT source_file FROM emails ORDER BY created_at DESC'
        ).fetchall()
        return [r['source_file'] for r in rows]

    @staticmethod
    def _row_to_list_item(r) -> dict:
        return {
            'id': r['id'],
            'index': r['mail_index'],
            'subject': r['subject'] or '(无主题)',
            'from': r['from_addr'] or '',
            'date': r['date_iso'] or r['date_text'] or '',
            'has_attachments': bool(r['has_attachments']),
            'attachment_count': r['attachment_count'],
        }

    @staticmethod
    def _row_to_cleanup_row(r) -> dict:
        return {
            'id': r['id'],
            'archive_id': r['archive_id'],
            'subject': r['subject'] or '(无主题)',
            'from': r['from_addr'] or '',
            'date': r['date_iso'] or r['date_text'] or '',
            'raw_size': r['raw_size'] or 0,
            'attachment_count': r['attachment_count'],
            'md_file': r['md_file'] or '',
            'attachment_files': json.loads(r['attachment_files'] or '[]'),
        }

    @staticmethod
    def _row_to_detail(r) -> dict:
        return {
            'id': r['id'],
            'index': r['mail_index'],
            'message_id': r['message_id'],
            'subject': r['subject'] or '(无主题)',
            'from': r['from_addr'] or '',
            'to': r['to_addr'] or '',
            'cc': r['cc_addr'] or '',
            'date': r['date_iso'] or r['date_text'] or '',
            'has_attachments': bool(r['has_attachments']),
            'attachment_count': r['attachment_count'],
            'attachment_files': json.loads(r['attachment_files'] or '[]'),
            'attachment_names': json.loads(r['attachment_names'] or '[]'),
            'body_text': r['body_text'] or '',
            'body_html': r['body_html'] or '',
            'body_md': r['body_md'] or '',
            'md_file': r['md_file'] or '',
            'raw_size': r['raw_size'] or 0,
            'parse_error': r['parse_error'],
        }
