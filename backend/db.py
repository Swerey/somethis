"""数据库连接与建表（sqlite3 标准库实现，无额外依赖）"""

import os
import sqlite3
import threading
from contextlib import contextmanager

from config import DATABASE_PATH

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.path.dirname(BASE_DIR), "data")
# M6：数据库路径集中到 config（默认 data/hupu.db，测试可用环境变量 HUPU_DB_PATH 指向临时库）
DB_PATH = DATABASE_PATH

_lock = threading.RLock()

# 库文件级 journal_mode 只需成功设置一次（结果持久化在库文件头）
_WAL_READY = False
_WAL_LOCK = threading.Lock()


def _ensure_wal(conn=None) -> bool:
    """确保库为 WAL 模式，成功后置位 _WAL_READY，后续建连不再重复协商。"""
    global _WAL_READY
    if _WAL_READY:
        return True
    with _WAL_LOCK:
        if _WAL_READY:
            return True
        own = conn is None
        c = conn or sqlite3.connect(DB_PATH)
        try:
            mode = c.execute("PRAGMA journal_mode=WAL").fetchone()
            ok = bool(mode) and str(mode[0]).lower() == "wal"
            if own:
                c.commit()
        except Exception:
            ok = False
        finally:
            if own:
                c.close()
        _WAL_READY = ok
        return ok


# ---- 常驻保活连接 ----
# SQLite 在"最后一个连接关闭"时会做 WAL checkpoint 并删除 -wal 文件，Windows 下实测
# 每次 50~65ms。业务层 db_cursor 每次请求都要建 4~6 个连接，逐次关闭会把这些开销
# 全部串进响应时间（离线发弹幕因此被拖到 700ms）。这里保留一个只读保活的连接，
# 让库始终有活跃句柄，checkpoint 不再在每次 close 时发生。
_KEEPALIVE_ENABLED = os.environ.get("HUPU_DB_KEEPALIVE", "1") not in ("0", "false", "False")
_KEEPALIVE = {"conn": None}
_KEEPALIVE_LOCK = threading.Lock()


def keepalive_conn():
    """返回常驻保活连接（懒创建，不承担业务事务，仅用于避免频繁 WAL checkpoint）"""
    if not _KEEPALIVE_ENABLED:
        return None
    conn = _KEEPALIVE["conn"]
    if conn is not None:
        return conn
    with _KEEPALIVE_LOCK:
        if _KEEPALIVE["conn"] is not None:
            return _KEEPALIVE["conn"]
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        _KEEPALIVE["conn"] = conn
        return conn


def close_keepalive():
    """关闭常驻连接（测试收尾/临时库清理前调用）"""
    conn = _KEEPALIVE["conn"]
    _KEEPALIVE["conn"] = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # journal_mode=WAL 已持久化在库文件头，由 init_db() 一次性设置；
    # 此处若重复协商，Windows 下每次建连需 ~55ms，发一条弹幕要建 4~6 个连接，
    # 会把离线降级后的响应拖到 300ms 以上，故仅在 walset 未完成时才补设。
    if not _WAL_READY:
        _ensure_wal()
    if _KEEPALIVE["conn"] is None:
        keepalive_conn()
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def db_cursor():
    """获取游标上下文，自动提交/回滚/关闭"""
    conn = get_conn()
    try:
        with _lock:
            cur = conn.cursor()
            yield cur
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """创建所有数据表"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    _ensure_wal()          # 一次性把库切到 WAL（持久化），避免每次建连重复协商
    keepalive_conn()       # 保持一个活跃句柄，避免每次 close 触发 WAL checkpoint
    with db_cursor() as cur:
        cur.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            nickname TEXT NOT NULL DEFAULT '',
            avatar TEXT DEFAULT '',
            credit_score INTEGER NOT NULL DEFAULT 100,
            role TEXT NOT NULL DEFAULT 'user',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            file_path TEXT DEFAULT '',
            cover TEXT DEFAULT '',
            cover_url TEXT DEFAULT '',
            url TEXT DEFAULT '',
            audit_json TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            view_count INTEGER NOT NULL DEFAULT 0,
            duration INTEGER NOT NULL DEFAULT 0,
            category TEXT NOT NULL DEFAULT '闲聊',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            summary TEXT DEFAULT '',
            category TEXT NOT NULL DEFAULT '闲聊',
            status TEXT NOT NULL DEFAULT 'visible',
            like_count INTEGER NOT NULL DEFAULT 0,
            comment_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'visible',
            parent_id INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (post_id) REFERENCES posts(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS danmaku (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'visible',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (video_id) REFERENCES videos(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS video_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'visible',
            parent_id INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (video_id) REFERENCES videos(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS violations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_id INTEGER NOT NULL DEFAULT 0,
            label TEXT NOT NULL DEFAULT '',
            risk_level TEXT NOT NULL DEFAULT 'low',
            action TEXT NOT NULL DEFAULT 'warned',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS post_likes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            UNIQUE(post_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS follows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            follow_user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            UNIQUE(user_id, follow_user_id)
        );

        -- 站内通知：评论/回复/点赞/关注/举报处置/申诉结果等事件落库，供个人中心通知页读取
        -- type: comment / reply / video_comment / video_reply / like / follow / report_result / appeal_result
        -- link 为站内相对地址，直接用于前端跳转，避免前端重复做类型映射
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            actor_id INTEGER DEFAULT NULL,
            type TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            target_type TEXT NOT NULL DEFAULT '',
            target_id INTEGER NOT NULL DEFAULT 0,
            link TEXT NOT NULL DEFAULT '',
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_notifications_user
            ON notifications(user_id, is_read, id);

        CREATE TABLE IF NOT EXISTS review_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL,
            source_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            label TEXT NOT NULL DEFAULT '',
            risk_level TEXT NOT NULL DEFAULT 'mid',
            status TEXT NOT NULL DEFAULT 'pending',
            action TEXT DEFAULT '',
            handled_by INTEGER DEFAULT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            handled_at TEXT
        );

        CREATE TABLE IF NOT EXISTS live_rooms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            cover TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'off',
            viewer_count INTEGER NOT NULL DEFAULT 0,
            started_at TEXT,
            stream_type TEXT NOT NULL DEFAULT '',   -- 直播来源类型：camera=摄像头 / game=游戏画面（屏幕/窗口捕获）
            ended_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS live_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'visible',
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (room_id) REFERENCES live_rooms(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        -- 主页推荐轮播：仅存手动置顶项，自动聚合动态计算
        CREATE TABLE IF NOT EXISTS carousel_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_type TEXT NOT NULL CHECK (item_type IN ('post', 'video')),
            item_id INTEGER NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            start_at TEXT,
            end_at TEXT,
            created_by INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_carousel_type_id ON carousel_items(item_type, item_id);
        CREATE INDEX IF NOT EXISTS idx_carousel_order ON carousel_items(sort_order, created_at);

        CREATE TABLE IF NOT EXISTS appeals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            source_type TEXT NOT NULL,
            source_id INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            reply TEXT DEFAULT '',
            handled_by INTEGER DEFAULT NULL,
            handled_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS credit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            delta INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            ref_id INTEGER DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operator_id INTEGER NOT NULL DEFAULT 0,
            action TEXT NOT NULL DEFAULT '',
            target_type TEXT DEFAULT '',
            target_id INTEGER DEFAULT 0,
            detail TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (operator_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS live_bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            ban_type TEXT NOT NULL DEFAULT 'kick',
            reason TEXT DEFAULT '',
            operator_id INTEGER DEFAULT NULL,
            expires_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (room_id) REFERENCES live_rooms(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS banned_words (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            word TEXT NOT NULL UNIQUE,
            category TEXT NOT NULL DEFAULT '辱骂暴力',
            risk_level TEXT NOT NULL DEFAULT 'mid',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE INDEX IF NOT EXISTS idx_violations_created ON violations(created_at);
        CREATE INDEX IF NOT EXISTS idx_violations_label ON violations(label);
        CREATE INDEX IF NOT EXISTS idx_posts_category ON posts(category);
        CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_at);
        CREATE INDEX IF NOT EXISTS idx_posts_like ON posts(like_count, created_at);
        CREATE INDEX IF NOT EXISTS idx_posts_user ON posts(user_id);
        CREATE INDEX IF NOT EXISTS idx_comments_user ON comments(user_id);
        CREATE INDEX IF NOT EXISTS idx_danmaku_user ON danmaku(user_id);
        CREATE INDEX IF NOT EXISTS idx_danmaku_video ON danmaku(video_id);
        CREATE INDEX IF NOT EXISTS idx_comments_post ON comments(post_id);
        CREATE INDEX IF NOT EXISTS idx_video_comments_video ON video_comments(video_id);
        CREATE INDEX IF NOT EXISTS idx_review_queue_status ON review_queue(status);
        CREATE INDEX IF NOT EXISTS idx_live_rooms_status ON live_rooms(status);
        CREATE INDEX IF NOT EXISTS idx_live_messages_room ON live_messages(room_id);
        CREATE INDEX IF NOT EXISTS idx_appeals_user ON appeals(user_id);
        CREATE INDEX IF NOT EXISTS idx_appeals_status ON appeals(status);
        CREATE INDEX IF NOT EXISTS idx_credit_log_user ON credit_log(user_id);
        CREATE INDEX IF NOT EXISTS idx_audit_log_op ON audit_log(operator_id);
        CREATE INDEX IF NOT EXISTS idx_live_bans_room ON live_bans(room_id);
        -- S5：数据量大时防慢查询 —— 弹幕/评论按 视频/帖子 + 状态 + 时间 复合索引
        CREATE INDEX IF NOT EXISTS idx_danmaku_video_status ON danmaku(video_id, status, id);
        CREATE INDEX IF NOT EXISTS idx_comments_post_status ON comments(post_id, status, id);
        CREATE INDEX IF NOT EXISTS idx_video_comments_video_status ON video_comments(video_id, status, id);
        CREATE INDEX IF NOT EXISTS idx_violations_user_created ON violations(user_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_review_queue_status_risk ON review_queue(status, risk_level, created_at);
        CREATE INDEX IF NOT EXISTS idx_live_messages_room_status ON live_messages(room_id, status, id);
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,          -- 举报人
            target_type TEXT NOT NULL,          -- posts/videos/danmaku/comments/video_comments/live_messages
            target_id INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT '',    -- 举报理由（可空）
            status TEXT NOT NULL DEFAULT 'pending',   -- pending/resolved
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            handled_by INTEGER,
            handled_at TEXT,
            handled_note TEXT NOT NULL DEFAULT '',    -- 处置备注（批次五新增）
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status);
        CREATE INDEX IF NOT EXISTS idx_reports_target ON reports(target_type, target_id);
        CREATE INDEX IF NOT EXISTS idx_reports_user ON reports(user_id);
        """)

        # 兼容已有库：users 表补充 status 字段（封禁状态 active/banned）
        user_cols = cur.execute("PRAGMA table_info(users)").fetchall()
        if not any(c["name"] == "status" for c in user_cols):
            cur.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        # users 补 banned_reason / banned_until（封禁原因与到期时间，T11）
        if not any(c["name"] == "banned_reason" for c in user_cols):
            cur.execute("ALTER TABLE users ADD COLUMN banned_reason TEXT DEFAULT ''")
        if not any(c["name"] == "banned_until" for c in user_cols):
            cur.execute("ALTER TABLE users ADD COLUMN banned_until TEXT")
        # users 表 phone（手机号搜索，批次三B新增）
        if not any(c["name"] == "phone" for c in user_cols):
            cur.execute("ALTER TABLE users ADD COLUMN phone TEXT DEFAULT ''")

        # reports 补 handled_note（举报处置备注持久化，批次五新增）
        report_cols = cur.execute("PRAGMA table_info(reports)").fetchall()
        if not any(c["name"] == "handled_note" for c in report_cols):
            cur.execute("ALTER TABLE reports ADD COLUMN handled_note TEXT NOT NULL DEFAULT ''")

        # comments / video_comments 补 parent_id（楼中楼回复，0 表示顶层评论）
        comment_cols = cur.execute("PRAGMA table_info(comments)").fetchall()
        if not any(c["name"] == "parent_id" for c in comment_cols):
            cur.execute("ALTER TABLE comments ADD COLUMN parent_id INTEGER NOT NULL DEFAULT 0")
        vcomment_cols = cur.execute("PRAGMA table_info(video_comments)").fetchall()
        if not any(c["name"] == "parent_id" for c in vcomment_cols):
            cur.execute("ALTER TABLE video_comments ADD COLUMN parent_id INTEGER NOT NULL DEFAULT 0")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_comments_parent ON comments(parent_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_video_comments_parent ON video_comments(parent_id)")

        # videos 补 audit_json / url / cover_url（审核结果明细持久化与上传资源地址）
        video_cols = cur.execute("PRAGMA table_info(videos)").fetchall()
        if not any(c["name"] == "audit_json" for c in video_cols):
            cur.execute("ALTER TABLE videos ADD COLUMN audit_json TEXT DEFAULT ''")
        if not any(c["name"] == "url" for c in video_cols):
            cur.execute("ALTER TABLE videos ADD COLUMN url TEXT DEFAULT ''")
        if not any(c["name"] == "cover_url" for c in video_cols):
            cur.execute("ALTER TABLE videos ADD COLUMN cover_url TEXT DEFAULT ''")
        if not any(c["name"] == "duration" for c in video_cols):
            cur.execute("ALTER TABLE videos ADD COLUMN duration INTEGER NOT NULL DEFAULT 0")
        # 旧库补 category（视频分类全链路：上传/编辑/筛选/展示都需要该列）
        if not any(c["name"] == "category" for c in video_cols):
            cur.execute("ALTER TABLE videos ADD COLUMN category TEXT NOT NULL DEFAULT '闲聊'")

        # violations 补 reverted（误判回退标记：1=已回退信用，0=未回退）
        viol_cols = cur.execute("PRAGMA table_info(violations)").fetchall()
        if not any(c["name"] == "reverted" for c in viol_cols):
            cur.execute("ALTER TABLE violations ADD COLUMN reverted INTEGER NOT NULL DEFAULT 0")

        # posts 补 summary（帖子简介字段，用户互访主页/帖子卡片展示）
        post_cols = cur.execute("PRAGMA table_info(posts)").fetchall()
        if not any(c["name"] == "summary" for c in post_cols):
            cur.execute("ALTER TABLE posts ADD COLUMN summary TEXT DEFAULT ''")

        # live_rooms 补 stream_type / ended_at（摄像头/游戏直播来源类型、结束时间，兼容已有库）
        live_cols = cur.execute("PRAGMA table_info(live_rooms)").fetchall()
        if not any(c["name"] == "stream_type" for c in live_cols):
            cur.execute("ALTER TABLE live_rooms ADD COLUMN stream_type TEXT NOT NULL DEFAULT ''")
        if not any(c["name"] == "ended_at" for c in live_cols):
            cur.execute("ALTER TABLE live_rooms ADD COLUMN ended_at TEXT")

        # 默认管理员账号 admin/admin123
        cur.execute("SELECT id FROM users WHERE username=?", ("admin",))
        if cur.fetchone() is None:
            from auth import hash_password
            cur.execute(
                "INSERT INTO users (username, password_hash, nickname, role, credit_score) VALUES (?,?,?,?,?)",
                ("admin", hash_password("admin123"), "管理员", "admin", 100),
            )

        # M6：确保系统操作者用户 id=0 存在（audit_log 外键约束），供自动处置（模型/词典拦截等）写审计日志
        cur.execute(
            "INSERT OR IGNORE INTO users (id, username, password_hash, nickname, role, credit_score) "
            "VALUES (0, 'system', '*', '系统', 'admin', 100)"
        )
