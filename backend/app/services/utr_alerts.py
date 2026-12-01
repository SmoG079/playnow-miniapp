from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.core.logger import get_logger
from app.models.models import Notification, NotificationType, User, UserRole
from app.services.utr_website.client import UTRAuthError, UTRHTTPError, UTRScoreOutcomeUnknown

logger = get_logger(__name__)


def error_reason(error):
    upstream = error.__context__ if isinstance(error, HTTPException) else error
    if isinstance(upstream, UTRHTTPError):
        return f"UTR 接口返回 HTTP {upstream.status_code}"
    if isinstance(upstream, UTRAuthError):
        return "UTR 会话校验未通过"
    if isinstance(upstream, UTRScoreOutcomeUnknown):
        return "UTR 写入回执无法核实"
    if isinstance(error, HTTPException):
        return f"同步请求返回 HTTP {error.status_code}"
    return f"{type(error).__name__}，请核对服务日志"


async def notify(db, operation, reason, *, tournament_id=None, match_id=None):
    public_id = get_settings().UTR_ALERT_USER_PUBLIC_ID
    if not public_id:
        logger.warning("UTR %s alert has no configured recipient (match=%s): %s", operation, match_id, reason)
        return
    title = f"UTR {operation}待处理"
    if match_id is not None:
        title += f" · 场次 #{match_id}"
    try:
        async with db.begin_nested():
            user_id = await db.scalar(select(User.id).where(
                User.public_id == public_id, User.role == UserRole.platform_admin,
            ).with_for_update())
            if user_id is None:
                logger.warning("UTR alert recipient is not a platform administrator")
                return
            recent = await db.scalar(select(Notification.id).where(
                Notification.user_id == user_id, Notification.title == title,
                Notification.created_at >= datetime.utcnow() - timedelta(hours=6),
            ).limit(1).with_for_update())
            if recent is not None:
                return
            if tournament_id is None:
                content = f"{reason}。页面继续显示上次同步的数据。"
            else:
                content = f"比赛 #{tournament_id}，场次 #{match_id}。{reason}。本地比分已保留，请在比赛记录中核对或补处理。"
            db.add(Notification(user_id=user_id, type=NotificationType.system, title=title,
                                content=content, ref_id=tournament_id,
                                ref_type="utr_score" if tournament_id is not None else None))
    except SQLAlchemyError as exc:
        logger.error("UTR alert persistence failed (match=%s): %s", match_id, type(exc).__name__)
