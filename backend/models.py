"""数据模型定义：表结构常量与状态枚举"""

# ---- 用户信用分规则 ----
CREDIT_PENALTY = {
    "high": 5,   # 高危违规扣 5 分
    "mid": 3,    # 中危违规扣 3 分
    "low": 1,    # 低危违规扣 1 分
}

CREDIT_RECOVER = 1          # 每发布 1 条通过审核的内容恢复 1 分（上限 100）
CREDIT_DAILY_RECOVER_LIMIT = 3  # 每日最多恢复 3 分（T12）

# ---- 存疑审核队列状态 ----
REVIEW_PENDING = "pending"
REVIEW_RESOLVED = "resolved"
REVIEW_AUTO_FOLDED = "auto_folded"

# ---- 申诉状态 ----
APPEAL_PENDING = "pending"
APPEAL_APPROVED = "approved"
APPEAL_REJECTED = "rejected"

# ---- 直播间封禁类型 ----
BAN_KICK = "kick"
BAN_MUTE = "mute"

# ---- 审核动作 ----
ACTION_BLOCKED = "blocked"
ACTION_FOLDED = "folded"
ACTION_WARNED = "warned"
ACTION_BANNED = "banned"
ACTION_REVERTED = "reverted"

# ---- 内容状态 ----
# visible: 正常展示
# folded:  折叠显示（中危违规）
# blocked: 拦截（高危违规，不展示）
# warned:  低危提示（展示但标注提示）
# banned:  管理员确认封禁（不展示）
STATUS_VISIBLE = "visible"
STATUS_FOLDED = "folded"
STATUS_BLOCKED = "blocked"
STATUS_WARNED = "warned"
STATUS_BANNED = "banned"
# deleted:  作者主动删除（软删除，数据处理与不展示，可从举报/审计记录追溯）
STATUS_DELETED = "deleted"

# ---- 视频状态 ----
STATUS_VIDEO_PENDING = "pending"
STATUS_VIDEO_APPROVED = "approved"
STATUS_VIDEO_REJECTED = "rejected"
# offline:  作者主动下架（软下架，不再进入公开列表与详情，作者可重新上架）
STATUS_VIDEO_OFFLINE = "offline"

# ---- 用户状态 ----
USER_STATUS_ACTIVE = "active"
USER_STATUS_BANNED = "banned"

# ---- 违规来源类型 ----
SOURCE_POST = "posts"
SOURCE_COMMENT = "comments"
SOURCE_VIDEO_COMMENT = "video_comment"
SOURCE_DANMAKU = "danmaku"
SOURCE_VIDEO = "videos"
SOURCE_LIVE = "live"
# 直播开播标题待审（P0-2c 收尾）：标题在房间创建前就被审核拒绝/降级待审时的留痕来源。
# 与 SOURCE_LIVE（直播弹幕，实体表 live_messages）严格区分：该来源没有可恢复的房间/
# 消息实体（source_id 固定为 0），因此 admin 侧不存在 _BAN_TARGET / _RESTORE_TARGET
# 映射，处置时只标记 review_queue 状态与结论，不做任何内容表 UPDATE。
SOURCE_LIVE_TITLE = "live_room_title"

# ---- 风险等级 ----
RISK_HIGH = "high"
RISK_MID = "mid"
RISK_LOW = "low"

# ---- 六分类标签 ----
LABEL_MAP = {
    0: "正常",
    1: "色情低俗",
    2: "辱骂暴力",
    3: "广告引流",
    4: "敏感言论",
    5: "歧视煽动",
}

# 标签 -> 风险等级
LABEL_RISK = {
    "色情低俗": RISK_HIGH,
    "敏感言论": RISK_HIGH,
    "辱骂暴力": RISK_MID,
    "歧视煽动": RISK_MID,
    "广告引流": RISK_LOW,
}

# 板块分类
CATEGORIES = ["推荐", "科技", "游戏", "影视", "数码", "体育", "生活", "求助", "闲聊"]
