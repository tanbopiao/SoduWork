"""Trusted publisher keys for signed enterprise plugin packages."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from ..db import get_session
from ..deps import require_perm
from ..models import User
from ..services import audit, plugin_signatures, rbac


router = APIRouter(prefix="/api/v1/admin/plugin-publishers",
                   tags=["plugin-publishers"])


async def _scope(session: AsyncSession, user: User) -> set[str] | None:
    return await rbac.scope_org_ids(session, user)


async def _row(session: AsyncSession, user: User, row_id: str) -> am.PluginPublisherKey:
    row = await session.get(am.PluginPublisherKey, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="可信发布者不存在")
    scope = await _scope(session, user)
    if scope is not None and row.org_id is not None and row.org_id not in scope:
        raise HTTPException(status_code=403, detail="可信发布者不在你的组织范围内")
    if row.org_id is None and not user.is_super:
        raise HTTPException(status_code=403, detail="平台级可信发布者只允许超级管理员管理")
    return row


@router.get("")
async def list_publishers(
    user: User = Depends(require_perm("plugin.manage")),
    session: AsyncSession = Depends(get_session),
):
    scope = await _scope(session, user)
    query = select(am.PluginPublisherKey).order_by(
        am.PluginPublisherKey.status, am.PluginPublisherKey.created_at.desc())
    if scope is not None:
        query = query.where(or_(
            am.PluginPublisherKey.org_id.is_(None),
            am.PluginPublisherKey.org_id.in_(scope or {"__none__"})))
    rows = list((await session.execute(query)).scalars().all())
    return {"items": [plugin_signatures.key_api(row) for row in rows]}


@router.post("")
async def add_publisher(
    body: dict = Body(default_factory=dict),
    user: User = Depends(require_perm("plugin.manage")),
    session: AsyncSession = Depends(get_session),
):
    requested = str(body.get("orgId") or "").strip() or None
    org_id = requested if user.is_super else user.org_id
    if requested and not user.is_super:
        scope = await _scope(session, user)
        if scope is not None and requested not in scope:
            raise HTTPException(status_code=403, detail="不能为组织范围外登记发布者")
        org_id = requested
    if org_id is None and not user.is_super:
        raise HTTPException(status_code=403, detail="当前账号没有可管理的组织")
    try:
        row = await plugin_signatures.create_key(session, body, user, org_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await audit.log(
        session, user, "plugin.publisher_add", "plugin_publisher_key",
        row.id, row.publisher_name,
        {"keyId": row.key_id, "fingerprint": row.fingerprint, "orgId": row.org_id})
    return plugin_signatures.key_api(row)


@router.post("/{row_id}/revoke")
async def revoke_publisher(
    row_id: str,
    body: dict = Body(default_factory=dict),
    user: User = Depends(require_perm("plugin.manage")),
    session: AsyncSession = Depends(get_session),
):
    row = await _row(session, user, row_id)
    if row.status == "revoked":
        return plugin_signatures.key_api(row)
    note = str(body.get("note") or "").strip()[:1200]
    await plugin_signatures.revoke_key(session, row)
    await audit.log(
        session, user, "plugin.publisher_revoke", "plugin_publisher_key",
        row.id, row.publisher_name,
        {"keyId": row.key_id, "fingerprint": row.fingerprint, "note": note,
         "existingVersions": "unchanged"})
    return plugin_signatures.key_api(row)


def _version_item(version: am.PluginVersion, plugin: am.Plugin | None) -> dict:
    return {
        "versionId": version.id,
        "pluginId": version.plugin_id,
        "pluginName": str(plugin.name) if plugin is not None else "",
        "version": version.version,
        "trustState": version.trust_state,
        "enabled": bool(version.enabled),
        "createdAt": int(version.created_at.timestamp() * 1000) if version.created_at else None,
    }


async def _plugins(session: AsyncSession, versions: list[am.PluginVersion]) -> dict:
    plugin_ids = {version.plugin_id for version in versions}
    rows = (await session.execute(select(am.Plugin).where(
        am.Plugin.id.in_(plugin_ids or {"__none__"})))).scalars().all()
    return {row.id: row for row in rows}


@router.get("/{row_id}/versions")
async def list_publisher_versions(
    row_id: str,
    user: User = Depends(require_perm("plugin.manage")),
    session: AsyncSession = Depends(get_session),
):
    """Versions signed by this publisher key, with their current trust state.

    Key revocation deliberately leaves published versions untouched; this
    listing is the follow-up view an administrator needs to decide which
    versions to revoke precisely.
    """
    row = await _row(session, user, row_id)
    versions = await plugin_signatures.versions_signed_by(session, row)
    plugins = await _plugins(session, versions)
    return {"items": [
        _version_item(version, plugins.get(version.plugin_id)) for version in versions]}


@router.post("/{row_id}/revoke-versions")
async def revoke_publisher_versions(
    row_id: str,
    body: dict = Body(default_factory=dict),
    user: User = Depends(require_perm("plugin.manage")),
    session: AsyncSession = Depends(get_session),
):
    """Revoke selected versions signed by this publisher key.

    Only versions whose provenance fingerprint matches this key and that are
    currently approved and enabled are affected; everything else is reported
    as skipped. Each revocation reuses the standard version transition
    (trust state, plugin enablement, bindings), notifies affected accounts,
    and writes one audit entry per version.
    """
    row = await _row(session, user, row_id)
    requested = body.get("versionIds")
    if (not isinstance(requested, list) or not requested
            or not all(isinstance(item, str) and item.strip() for item in requested)):
        raise HTTPException(status_code=422, detail="请提供要撤销的版本列表 versionIds")
    if len(requested) > 100:
        raise HTTPException(status_code=422, detail="单次最多撤销 100 个版本")
    note = str(body.get("note") or "").strip()[:1200]
    versions = await plugin_signatures.versions_signed_by(session, row)
    by_id = {version.id: version for version in versions}
    unknown = [item for item in requested if item not in by_id]
    if unknown:
        raise HTTPException(status_code=400,
                            detail="以下版本不在该发布者密钥的签名范围内：%s"
                                   % "、".join(unknown[:8]))
    from ..services import plugin_lifecycle_notifications, plugin_service
    notices: list = []
    revoked, skipped = [], []
    locked: set[str] = set()
    for version_id in requested:
        version = by_id[version_id]
        if version.trust_state != "approved" or not version.enabled:
            skipped.append(version.id)
            continue
        plugin = await session.get(am.Plugin, version.plugin_id)
        if plugin is None:
            skipped.append(version.id)
            continue
        if plugin.id not in locked:
            await plugin_lifecycle_notifications.lock_plugin(session, plugin)
            locked.add(plugin.id)
        await plugin_service.approve_version(
            session, version, False, user.display_name or user.username, commit=False)
        notices.extend(await plugin_lifecycle_notifications.create(
            session, plugin, user, "revoked", version=version))
        audit.add(session, user, "plugin.publisher_version_revoke", "plugin_version",
                  version.id, f"{plugin.name} {version.version}",
                  {"pluginId": plugin.id, "versionId": version.id,
                   "version": version.version, "publisherKeyId": row.key_id,
                   "fingerprint": row.fingerprint, "note": note})
        revoked.append(version.id)
    await session.commit()
    await plugin_lifecycle_notifications.publish(session, notices)
    return {"revoked": revoked, "skipped": skipped}
