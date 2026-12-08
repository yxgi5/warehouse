# -*- coding: utf-8 -*-
"""数据库层：连接、建表、迁移、备份、孤儿检测、路径解析。

设计约定（Phase 3 重构）：
- 本模块不依赖 streamlit，可被单元测试直接 import。
- 一切路径基于本文件所在目录（BASE_DIR），目录改名/搬移后依然可用。
- 连接缓存（st.cache_resource）放在 app.py 入口层做，这里只提供原始函数。
"""
import os
import re
import sqlite3
import hashlib
import uuid
import zipfile
import logging
import logging.handlers
import tempfile
from datetime import date, datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "warehouse.db")
PHOTOS_DIR = os.path.join(BASE_DIR, "photos")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")
LOG_DIR = os.path.join(BASE_DIR, "logs")
LOG_PATH = os.path.join(LOG_DIR, "warehouse.log")

logger = logging.getLogger("warehouse")

# 进程级后台任务结果（app.py 每 rerun 读取；模块只 import 一次，跨 rerun/线程持久）：
# - backup_path：后台线程自动备份完成后写入的 zip 路径（同步打包 1.9GB photos 会把
#   会话首屏阻塞数秒~数十秒，是「刷新后加载极慢」的头号原因，故移入后台线程）
# - orphans / orphans_ts：孤儿图片扫描结果与时间戳（10 分钟内复用，刷新页面不再
#   对数千张图片逐个 os.path.exists）
BG = {"backup_path": None, "orphans": None, "orphans_ts": 0.0}


def setup_logging():
    """配置滚动日志文件（1MB × 3 份）。幂等：重复调用不会叠加 handler。"""
    os.makedirs(LOG_DIR, exist_ok=True)
    if not logger.handlers:
        handler = logging.handlers.RotatingFileHandler(
            LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    return logger


def get_conn():
    """建立新连接并开启外键约束。
    check_same_thread=False：连接可被 st.cache_resource 缓存复用，
    Streamlit 每次 rerun 可能在不同线程执行脚本（串行），SQLite 本身线程安全。
    """
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA foreign_keys=ON")
    # WAL：读写不互斥，跨连接的并发读/写不再抛 database is locked；
    # busy_timeout：写锁短暂争用时等待 5s 而非立刻报错。备份走 VACUUM INTO
    # 快照（WAL 感知），不受 journal_mode 切换影响。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


# --- 初始化数据库 ---
def fix_image_extensions(conn):
    """一次性修正：历史上传把 .jpg 名强加给非 JPEG 内容（浏览器另存为/来源误导），
    导致展示 MIME 与内容不符、重传被「内容与扩展名不符」拒绝。按内容魔数重命名为
    真实后缀并更新 DB，幂等（已正确则不动；文件缺失/重名冲突则跳过）。"""
    for table in ('images', 'container_images'):
        rows = conn.execute(f"SELECT id, file_path FROM {table}").fetchall()
        for rid, path in rows:
            if not path:
                continue
            abs_p = img_abs_path(path)
            if not os.path.isfile(abs_p):
                continue
            try:
                with open(abs_p, 'rb') as f:
                    head = f.read(32)
            except Exception:
                continue
            real = _detect_image_ext(head)
            cur_ext = os.path.splitext(abs_p)[1].lower().lstrip('.')
            if not real or real == cur_ext:
                continue
            new_abs = os.path.join(os.path.dirname(abs_p),
                                   os.path.splitext(os.path.basename(abs_p))[0] + '.' + real)
            if os.path.exists(new_abs):
                continue
            try:
                os.rename(abs_p, new_abs)
            except Exception:
                continue
            # 按原存储风格重建相对路径（absolute / relative / bare）
            if os.path.isabs(path):
                new_stored = new_abs
            else:
                d, base = os.path.split(path)
                new_base = os.path.splitext(base)[0] + '.' + real
                new_stored = os.path.join(d, new_base) if d else new_base
            conn.execute(f"UPDATE {table} SET file_path=? WHERE id=?", (new_stored, rid))
    conn.commit()


def init_db(conn=None):
    """建表 + 迁移（幂等）。可传入已有连接（推荐），否则自建。"""
    own = conn is None
    conn = conn or get_conn()
    try:
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS containers (
            id INTEGER PRIMARY KEY, name TEXT UNIQUE, parent_id INTEGER
                REFERENCES containers(id) ON DELETE RESTRICT, location TEXT, note TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY, item_no TEXT UNIQUE, name TEXT, container_id INTEGER
                REFERENCES containers(id) ON DELETE RESTRICT,
            purchase_date TEXT, platform TEXT, order_no TEXT, price REAL,
            features TEXT, description TEXT, tags TEXT,
            quantity INTEGER NOT NULL DEFAULT 1, unit TEXT)''')
        migrate_schema(conn)   # 旧版无外键的表结构升级（必须先于新表创建）
        migrate_container_note(conn)   # 旧库 containers 补 note 列（幂等）
        migrate_images_shared(conn)   # images 升级为图片池+item_images（多物品共用，幂等）
        migrate_item_qty(conn)        # 旧 items 补 quantity/unit 列（幂等）
        c.execute('''CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS item_tags (
            item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            PRIMARY KEY (item_id, tag_id))''')
        # 物品手动关联（item_links）：无向关系只存一行，a<b 规范化（CHECK 约束）；
        # 任一端物品删除时级联清关联。共用图片的关系不入库，由 item_images 实时推导。
        c.execute('''CREATE TABLE IF NOT EXISTS item_links (
            a_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            b_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            PRIMARY KEY (a_id, b_id),
            CHECK (a_id < b_id))''')
        # 容器图片表（Phase 6：与 items 的 images 表独立，互不干扰）
        c.execute('''CREATE TABLE IF NOT EXISTS container_images (
            id INTEGER PRIMARY KEY, container_id INTEGER
                REFERENCES containers(id) ON DELETE CASCADE,
            file_path TEXT, sort_order INTEGER)''')
        fix_image_extensions(conn)     # 错后缀图片按内容重命名（幂等，建表后执行）
        migrate_tags(conn)     # 旧版 items.tags 逗号字符串一次性拆入关联表
        # 不内置种子容器：曾按「容器表为空」补插 Box_A01/Box_B02，用户删光容器后
        # 每次启动/rerun 都会复活，干扰真实录入。演示数据统一走 seed_demo_data.py。
        conn.commit()
        return conn
    finally:
        if own:
            conn.close()


# 标签迁移：把 items.tags 里的逗号分隔字符串拆成 tags/item_tags 关联，然后清空旧列
# 幂等：只处理 item_tags 中尚无记录的物品；重复运行不会丢数据
def migrate_tags(conn):
    c = conn.cursor()
    c.execute('''SELECT id, tags FROM items
                 WHERE tags IS NOT NULL AND TRIM(tags) != ''
                 AND id NOT IN (SELECT item_id FROM item_tags)''')
    rows = c.fetchall()
    if not rows:
        return
    for item_id, tags_str in rows:
        for tag in (t.strip() for t in tags_str.split(',') if t.strip()):
            c.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (tag,))
            c.execute("SELECT id FROM tags WHERE name=?", (tag,))
            tag_id = c.fetchone()[0]
            c.execute("INSERT OR IGNORE INTO item_tags (item_id, tag_id) VALUES (?, ?)", (item_id, tag_id))
        c.execute("UPDATE items SET tags='' WHERE id=?", (item_id,))
    conn.commit()


# 旧版表结构（无外键约束）升级为带外键的新结构，保留全部数据。
# 迁移是 rename→create→copy→drop 的多步 DDL：SQLite 的 DDL 隐式提交、无法靠
# rollback 撤销，任一步中断都会留下 *_old 半迁移状态。因此每组采用「先落数据
# (commit) 再删旧表」+ 下次运行按状态续迁（重入自愈），中断后自动恢复而不卡死/
# 丢数据；调用方（app.py）在 init_db 之前做整库备份，双重兜底。
def _has_table(conn, name):
    return conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone()[0] > 0


def _table_count(conn, name):
    """表行数（仅供内部迁移组函数使用，表名来自白名单常量）。"""
    return conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]


def _migrate_group(conn, table, create_sql, copy_sql, final_col=None):
    """把单张表迁移为带外键的新结构（幂等、可重入，容忍 *_old 残留）。

    状态机（old = {table}_old；final_col 为列级终态信号——图片池表无外键，
    无法单靠 foreign_key_list 判定，如池化 images 含 sha256 列）：
    - 已是终态（表带 FK，或表含 final_col 列）：只清理中断残留的 *_old。
      FK 版行数不足时补灌（上次 copy 未落库）；列级终态（图片池）数据自成
      体系、不经 copy_sql 灌入，只清残留不补灌；
    - *_old 存在而新表缺失：上次 rename 后建表失败 → 续建新表再补灌；
    - 常规路径：rename 保数据 → 建新表 → 补灌 → 删旧表。
    数据 commit 先于删旧表：任何中断点都有 *_old 可续迁，不丢数据。
    """
    old = f"{table}_old"
    fks = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    col_final = bool(final_col) and _has_table(conn, table) and any(
        r[1] == final_col for r in conn.execute(f"PRAGMA table_info({table})"))
    if fks or col_final:
        # 已是终态结构：仅需处理 *_old 残留（上次 copy 后 drop 中断/未落库）
        if _has_table(conn, old):
            if fks and _table_count(conn, table) < _table_count(conn, old):
                conn.execute(f"DELETE FROM {table}")
                conn.execute(copy_sql)
                conn.commit()   # 先落数据再清残留
            conn.execute(f"DROP TABLE {old}")
        return
    if not _has_table(conn, table) and not _has_table(conn, old):
        return   # 全新库：表由 init_db 的 CREATE IF NOT EXISTS 建好（直接带 FK）
    if not _has_table(conn, old):
        conn.execute(f"ALTER TABLE {table} RENAME TO {old}")   # 改名保数据
    if not _has_table(conn, table):
        conn.execute(create_sql)   # rename 后建表失败 → 续建
    # 以 *_old 为源补灌（空表或行数不足），先落数据再删旧表
    if _table_count(conn, table) < _table_count(conn, old):
        if _table_count(conn, table):
            conn.execute(f"DELETE FROM {table}")
        conn.execute(copy_sql)
        conn.commit()
    conn.execute(f"DROP TABLE {old}")


def migrate_schema(conn):
    """旧版无外键的 containers/items/images 升级为带外键新结构（保留全部数据）。

    逐组可重入自愈：任一步中断后下次运行自动续迁（半迁移状态检测），不卡死；
    与旧实现相比，混合状态（部分组已迁移）也可安全续完，而不是整体重跑报错。
    """
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        _migrate_group(
            conn, "containers",
            '''CREATE TABLE containers (
                id INTEGER PRIMARY KEY, name TEXT UNIQUE, parent_id INTEGER
                    REFERENCES containers(id) ON DELETE RESTRICT, location TEXT)''',
            "INSERT INTO containers (id, name, parent_id, location) "
            "SELECT id, name, parent_id, location FROM containers_old")
        _migrate_group(
            conn, "items",
            '''CREATE TABLE items (
                id INTEGER PRIMARY KEY, item_no TEXT UNIQUE, name TEXT, container_id INTEGER
                    REFERENCES containers(id) ON DELETE RESTRICT,
                purchase_date TEXT, platform TEXT, order_no TEXT, price REAL,
                features TEXT, description TEXT, tags TEXT,
                quantity INTEGER NOT NULL DEFAULT 1, unit TEXT)''',
            "INSERT INTO items (id, item_no, name, container_id, purchase_date, "
            "platform, order_no, price, features, description, tags, quantity, unit) "
            "SELECT id, item_no, name, container_id, purchase_date, "
            "platform, order_no, price, features, description, tags, 1, NULL FROM items_old")
        _migrate_group(
            conn, "images",
            '''CREATE TABLE images (
                id INTEGER PRIMARY KEY, item_id INTEGER REFERENCES items(id) ON DELETE CASCADE,
                file_path TEXT, sort_order INTEGER)''',
            "INSERT INTO images (id, item_id, file_path, sort_order) "
            "SELECT id, item_id, file_path, sort_order FROM images_old",
            final_col="sha256")   # 池化终态无外键，按 sha256 列识别（勿再迁移）
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


# 旧库 containers 补 note 列（容器文本附注）：ALTER TABLE ADD COLUMN 幂等——
# 新库建表已带 note（无操作）；经 migrate_schema rename→create→copy 重建的旧库
# 表结构不含 note（copy 源也无此列），在此补齐，历史容器 note 为空。
def migrate_container_note(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(containers)")}
    if 'note' not in cols:
        conn.execute("ALTER TABLE containers ADD COLUMN note TEXT")
        conn.commit()


# 物品补 quantity/unit 列（数量/单位）：ALTER TABLE ADD COLUMN 幂等——
# 新库建表已带（无操作）；经 migrate_schema rename→create→copy 重建的旧库
# 表结构不含这两列（copy 源也无此列），在此补齐，历史物品 quantity=1（原 price
# 视为单价，总价值=单价×数量，history 数据 quantity=1 价值不变）、unit 为空。
def migrate_item_qty(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    if 'quantity' not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")
    if 'unit' not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN unit TEXT")
    conn.commit()


# images 升级为「图片池 + item_images 关联表」（多物品可共用一张图）：
# 旧结构 images(item_id→items) 一图只属一物品；新结构图片本身入池（一份文件=一条记录，
# 内容 sha256 去重），物品↔图片多对多，图片在物品内的顺序存于关联行、互不影响。
# 幂等：item_images 已存在则跳过；历史库原地升级，保留全部 id 与数据，无需重新录入。
_IMAGES_POOL_DDL = '''CREATE TABLE images (
    id INTEGER PRIMARY KEY, file_path TEXT, sha256 TEXT)'''
_ITEM_IMAGES_DDL = '''CREATE TABLE item_images (
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    sort_order INTEGER,
    PRIMARY KEY (item_id, image_id))'''


def migrate_images_shared(conn):
    if conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='item_images'"
                    ).fetchone()[0]:
        return
    c = conn.cursor()
    cols = {r[1] for r in c.execute("PRAGMA table_info(images)")}
    if not cols:
        # 全新库：直接建图片池 + 关联表
        c.execute(_IMAGES_POOL_DDL)
        c.execute(_ITEM_IMAGES_DDL)
    elif 'item_id' in cols:
        # 旧 1:N 结构：原地重建为池表，原归属 1:1 搬入关联表（无主图片留在池中）
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            c.execute("ALTER TABLE images RENAME TO images_legacy")
            c.execute(_IMAGES_POOL_DDL)
            c.execute(_ITEM_IMAGES_DDL)
            c.execute("INSERT INTO images (id, file_path) SELECT id, file_path FROM images_legacy")
            c.execute('''INSERT INTO item_images (item_id, image_id, sort_order)
                         SELECT item_id, id, sort_order FROM images_legacy
                         WHERE item_id IS NOT NULL''')
            c.execute("DROP TABLE images_legacy")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
    else:
        # images 已是池结构（无 item_id 列，历史中断遗留）→ 仅补关联表
        c.execute(_ITEM_IMAGES_DDL)
    # 部分唯一索引：仅为新上传（sha256 非空）去重，历史行 NULL 不受影响
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_images_sha256 ON images(sha256) WHERE sha256 IS NOT NULL")
    conn.commit()


# 生成当日递增编号 ITEM_YYYYMMDD_###，查库取当日最大序号+1，杜绝撞 UNIQUE
def next_item_no(conn):
    today = date.today().strftime('%Y%m%d')
    prefix = f"ITEM_{today}_"
    max_seq = 0
    c = conn.cursor()
    c.execute("SELECT item_no FROM items WHERE item_no LIKE ?", (prefix + "%",))
    for (no,) in c.fetchall():
        m = re.match(rf"^ITEM_{today}_(\d+)$", no)
        if m:
            max_seq = max(max_seq, int(m.group(1)))
    return f"{prefix}{max_seq + 1:03d}"


# 启动时自动备份：db + photos 打包 zip，只保留最近 keep 份。
# db 先经 VACUUM INTO 生成一致性快照再入包：直接打包活跃 .db 文件在另一进程/
# 实例并发写入时可能是中间态（单实例串行下风险极低，但快照无成本）；
# SQLite <3.27 或快照失败时退回原文件直写。
def _consistent_db_snapshot():
    """VACUUM INTO 生成一致性 db 快照（临时文件）；失败返回 None 由调用方退直写。"""
    try:
        if sqlite3.sqlite_version_info < (3, 27):
            return None
        snap = os.path.join(tempfile.gettempdir(), f"wh_snap_{uuid.uuid4().hex}.db")
        c = sqlite3.connect(DB_PATH)
        try:
            c.execute("VACUUM INTO ?", (snap,))
        finally:
            c.close()
        return snap if os.path.exists(snap) else None
    except Exception as e:
        logger.warning("生成备份一致快照失败(退回直写): %r", e)
        return None


def backup_data(keep=10):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_path = os.path.join(BACKUP_DIR, f"backup_{ts}_{uuid.uuid4().hex[:4]}.zip")
    snap = None
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            if os.path.exists(DB_PATH):
                snap = _consistent_db_snapshot()
                if snap:
                    zf.write(snap, "warehouse.db")
                else:
                    zf.write(DB_PATH, "warehouse.db")
            if os.path.isdir(PHOTOS_DIR):
                for root, _, files in os.walk(PHOTOS_DIR):
                    for f in files:
                        full = os.path.join(root, f)
                        try:
                            arc = os.path.relpath(full, BASE_DIR)
                        except ValueError:
                            arc = os.path.basename(full)   # photos 目录跨盘时退化为文件名
                        zf.write(full, arc)
    finally:
        if snap and os.path.exists(snap):
            os.remove(snap)
    backups = sorted(
        (f for f in os.listdir(BACKUP_DIR) if f.startswith("backup_") and f.endswith(".zip")),
        key=lambda f: os.path.getmtime(os.path.join(BACKUP_DIR, f)))
    for old in backups[:-keep]:
        # 单个旧备份删除失败（被占用/无权限）不应拖垮本次备份
        try:
            os.remove(os.path.join(BACKUP_DIR, old))
        except OSError:
            logger.warning("删除旧备份失败(已跳过): %s", old)
    return zip_path


def last_backup_path():
    if not os.path.isdir(BACKUP_DIR):
        return None
    backups = sorted(
        (f for f in os.listdir(BACKUP_DIR) if f.startswith("backup_") and f.endswith(".zip")),
        key=lambda f: os.path.getmtime(os.path.join(BACKUP_DIR, f)))
    return os.path.join(BACKUP_DIR, backups[-1]) if backups else None


# 把数据库里的图片路径解析为真实文件路径：
# 兼容三种存法——绝对路径 / "photos/xxx.jpg" 相对前缀 / 纯文件名
def img_abs_path(path):
    if not path:
        return path
    if os.path.isabs(path):
        return path
    p = path.replace("\\", "/")
    if p.startswith("photos/"):
        p = p[len("photos/"):]
    return os.path.join(PHOTOS_DIR, p)


# 扫描图片表（物品图片池 + 容器），找出文件已不存在的孤儿记录。
# 返回 [(img_id, owner_label, path, table)]——owner_label 用于提示（物品 id / pool / 容器 id），
# table 供清理时选择 'images' / 'container_images' 删除。
def find_orphan_images(conn):
    orphans = []
    # 图片池：owner_label 取任一引用物品，未关联的标 pool（仅供提示/日志）
    for img_id, path in conn.execute("SELECT id, file_path FROM images"):
        if not os.path.exists(img_abs_path(path)):
            owner = conn.execute("SELECT item_id FROM item_images WHERE image_id=? LIMIT 1",
                                 (img_id,)).fetchone()
            label = f"item:{owner[0]}" if owner else "pool"
            orphans.append((img_id, label, path, "images"))
    for img_id, cid, path in conn.execute(
            "SELECT id, container_id, file_path FROM container_images"):
        if not os.path.exists(img_abs_path(path)):
            orphans.append((img_id, f"container:{cid}", path, "container_images"))
    return orphans


# 上传图片扩展名白名单（仅用于说明支持的格式集合 / 详情页 file_uploader 的 type 过滤）。
# 注意：落盘时**不依赖文件名后缀**识别格式——历史上传把 .jpg 名强加给非 JPEG 内容
# （浏览器另存为/来源误导），依赖后缀校验会误报「内容与扩展名不符」并拒绝保存。
# 一律以文件头魔数识别真实格式，支持的就按真实后缀落盘（见 _detect_image_ext）。
ALLOWED_IMAGE_EXTS = ('jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'heic')


def _detect_image_ext(data):
    """从文件头魔数识别真实图片格式，返回白名单内扩展名或 None（无法识别）。
    不依赖文件名后缀——因此 '.jpg' 名的 PNG 会被正确识别为 png。"""
    head = data[:32]
    if head.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if head.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if head.startswith(b'RIFF') and head[8:12] == b'WEBP':
        return 'webp'
    # AVIF/HEIC 均为 ISO-BMFF：4 字节长度后紧跟 'ftyp' 盒，品牌在字节 8~11
    if b'ftypavif' in head:
        return 'avif'
    if b'ftypheic' in head or b'ftypmif1' in head or b'ftyphevc' in head:
        return 'heic'
    return None


def _read_bytes(uploaded_file):
    """从类 file_uploader 对象读全部字节（兼容 getbuffer / read）。"""
    if hasattr(uploaded_file, 'getbuffer'):
        return bytes(uploaded_file.getbuffer())
    return bytes(uploaded_file.read())


def _resolve_image(uploaded_file):
    """校验并解析上传图片：返回 (ext, data)。以内容魔数为准识别真实格式；
    无法识别为支持格式则抛 ValueError（由 UI 层捕获展示）。不再要求文件名带扩展名，
    也不再用文件名后缀判定类型。"""
    data = _read_bytes(uploaded_file)
    ext = _detect_image_ext(data)
    if ext is None:
        raise ValueError("无法识别为支持的图片格式，已拒绝保存（疑似伪装/损坏文件；"
                         "支持: jpg/png/gif/webp/avif/heic）")
    return ext, data


def _save_image(uploaded_file, prefix):
    """通用落盘：按内容魔数识别真实格式后以真实后缀写入，返回纯文件名。
    不合法（无法识别格式）抛 ValueError。"""
    os.makedirs(PHOTOS_DIR, exist_ok=True)
    ext, data = _resolve_image(uploaded_file)
    filename = f"{prefix}_{uuid.uuid4().hex[:4]}.{ext}"
    with open(os.path.join(PHOTOS_DIR, filename), "wb") as f:
        f.write(data)
    return filename


def save_uploaded_file(uploaded_file, item_no):
    """把上传文件写入 photos/，返回纯文件名（物品图，前缀用 item_no）。"""
    return _save_image(uploaded_file, item_no)


def save_shared_image(conn, uploaded_file, prefix):
    """物品图片落盘（图片池去重版）：按内容 sha256 查重，已存在则复用原 image_id、
    不重复落盘；否则按内容魔数识别真实格式后写入 photos/ 再插入图片池。返回 image_id。
    不合法文件抛 ValueError；并发同内容由 INSERT OR IGNORE + 部分唯一索引兜底。"""
    ext, data = _resolve_image(uploaded_file)
    digest = hashlib.sha256(data).hexdigest()
    row = conn.execute("SELECT id FROM images WHERE sha256=?", (digest,)).fetchone()
    if row:
        return row[0]
    os.makedirs(PHOTOS_DIR, exist_ok=True)
    filename = f"{prefix}_{uuid.uuid4().hex[:4]}.{ext}"
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO images (file_path, sha256) VALUES (?, ?)",
                (filename, digest))
    # rowcount>0 才是真插入：IGNORE 撞唯一索引被忽略时 rowcount=0，而 lastrowid 仍
    # 指向本连接上一次成功插入的行——误判会写出库中无记录的孤儿文件并返回错误 image_id
    if cur.rowcount:
        with open(os.path.join(PHOTOS_DIR, filename), "wb") as f:
            f.write(data)
        return cur.lastrowid
    # 并发兜底：同内容已被并发请求插入 → 复用它的 id（本请求未落盘，无残留文件）
    row = conn.execute("SELECT id FROM images WHERE sha256=?", (digest,)).fetchone()
    return row[0]


def save_container_image(uploaded_file, container_id):
    """把容器照片写入 photos/，返回纯文件名（前缀用 CT_{id}）。"""
    return _save_image(uploaded_file, f"CT_{container_id}")
