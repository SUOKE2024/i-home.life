"""文件附件 Service — 文件上传/下载/删除操作"""
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select

from app.config import get_settings
from app.models.file_attachment import FileAttachment
from app.models.project import Project
from app.models.user import User

# 项目附件单文件上限（/api/files/upload）
PROJECT_FILE_MAX_BYTES = 20 * 1024 * 1024


class StorageQuotaExceededError(Exception):
    """项目业主名下附件总量超过 project_file_storage_quota_bytes。"""


async def _enforce_owner_storage_quota(db: AsyncSession, project_id: str, incoming: int) -> None:
    quota = get_settings().project_file_storage_quota_bytes
    if quota <= 0:
        return
    owner_id = (
        await db.execute(select(Project.owner_id).where(Project.id == project_id))
    ).scalar_one_or_none()
    if owner_id is None:
        return
    # 锁定业主行，串行化同一业主的并发上传，避免各自读到旧用量后同时越过配额
    await db.execute(select(User.id).where(User.id == owner_id).with_for_update())
    used = (
        await db.execute(
            select(func.coalesce(func.sum(FileAttachment.file_size), 0))
            .select_from(FileAttachment)
            .join(Project, Project.id == FileAttachment.project_id)
            .where(Project.owner_id == owner_id)
        )
    ).scalar_one()
    if int(used) + incoming > quota:
        raise StorageQuotaExceededError(
            f"项目附件存储配额已满（上限 {quota // (1024 * 1024)}MB），请清理旧文件后再上传"
        )


async def upload_file(
    db: AsyncSession,
    project_id: str,
    filename: str,
    file_data: bytes,
    content_type: str = "application/octet-stream",
    category: str = "other",
    message_id: str | None = None,
) -> FileAttachment:
    await _enforce_owner_storage_quota(db, project_id, len(file_data))
    attachment = FileAttachment(
        project_id=project_id,
        message_id=message_id,
        filename=filename,
        content_type=content_type,
        file_size=len(file_data),
        category=category,
        file_data=file_data,
    )
    db.add(attachment)
    await db.commit()
    await db.refresh(attachment)
    return attachment


async def get_file(db: AsyncSession, file_id: str) -> FileAttachment | None:
    """获取文件完整信息（含二进制数据）"""
    result = await db.execute(
        select(FileAttachment).where(FileAttachment.id == file_id)
    )
    return result.scalar_one_or_none()


async def get_file_metadata(
    db: AsyncSession, file_id: str,
) -> FileAttachment | None:
    """获取文件元数据（不含二进制数据）"""
    result = await db.execute(
        select(FileAttachment).where(FileAttachment.id == file_id)
    )
    return result.scalar_one_or_none()


async def list_project_files(
    db: AsyncSession,
    project_id: str,
    category: str | None = None,
    skip: int = 0,
    limit: int = 50,
) -> list[FileAttachment]:
    stmt = (
        select(FileAttachment)
        .where(FileAttachment.project_id == project_id)
        .order_by(FileAttachment.created_at.desc())
        .offset(skip)
        .limit(limit)
    )
    if category:
        stmt = stmt.where(FileAttachment.category == category)

    result = await db.execute(stmt)
    return list(result.scalars().all())


async def delete_file(db: AsyncSession, file_id: str) -> bool:
    attachment = await get_file(db, file_id)
    if not attachment:
        return False
    await db.delete(attachment)
    await db.commit()
    return True
