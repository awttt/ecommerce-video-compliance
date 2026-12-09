import csv
import io
import re
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from admin_app import auth_relay
from admin_app.config import get_settings
from admin_app.db import get_db
from admin_app.deps import client_ip, current_user, require
from admin_app.models import (
    AppSetting,
    AuditLog,
    Device,
    Invite,
    Member,
    QuotaAllocation,
    SessionToken,
    Tenant,
)
from admin_app.present import (
    audit_dict,
    device_dict,
    invite_dict,
    member_brief,
    member_dict,
    quota_dict,
    tenant_dict,
)
from admin_app.relay import apply_credentials, relay_mode
from admin_app.security import (
    decode_token,
    hash_password,
    new_access_token,
    new_refresh_value,
    sha256_text,
    verify_password,
)
from admin_app.company_rules import (
    approve_company_rule,
    batch_review_company_rules,
    document_dict,
    list_own_submissions,
    list_pending_submissions,
    pending_company_rules,
    read_company_rule,
    reject_company_rule,
    submission_dict as company_submission_dict,
    submit_company_rule,
    update_company_rule,
)
from admin_app.shared_rules import (
    approve_shared_rule,
    list_approved_shared_rules,
    list_own_shared_rules,
    list_pending_shared_rules,
    reject_shared_rule,
    shared_rule_dict,
    submit_shared_rule,
)
from admin_app.service import (
    accept_invite,
    allocate,
    allocate_batch,
    audit,
    bind_device,
    consumption_report,
    create_tenant,
    create_member,
    disable_member,
    enable_member,
    invite_member,
    reconcile,
    relay_report,
    resolve_tenant,
    revoke_device,
    set_tenant_status,
    sync_relay,
    trend,
    usage_rows,
    visible_member_ids,
)
from admin_app.timeutil import utcnow

router = APIRouter(prefix="/v1")
_COLUMNS = ("时间点", "类别", "来源", "原文", "位置", "置信度", "判定理由", "备注")


class LoginBody(BaseModel):
    email: str
    password: str


class SsoBody(BaseModel):
    """桌面工具已经登录时带过来的中转站令牌，用来换后台会话。"""

    access_token: str
    refresh_token: str = ""
    expires_in: int | None = None


class ImageGroupBody(BaseModel):
    """桌面端补生图分组时只带当前用户自己的中转站令牌。不接收用户编号。"""

    access_token: str = ""


class TotpBody(BaseModel):
    challenge: str = ""
    totp_code: str = ""


class RefreshBody(BaseModel):
    refresh_token: str


class ProfileBody(BaseModel):
    name: str = ""


class PasswordBody(BaseModel):
    old_password: str = ""
    new_password: str = ""


class TenantBody(BaseModel):
    name: str
    admin_email: str
    admin_name: str = ""
    admin_password: str = ""
    seats: int = 10


class StatusBody(BaseModel):
    status: str
    disable_members: bool = False


class InviteBody(BaseModel):
    email: str
    name: str = ""
    role: str = "member"
    tenant_id: int | None = None
    initial_amount: float = 0


class CreateMemberBody(BaseModel):
    email: str
    name: str = ""
    password: str = ""
    role: str = "member"
    tenant_id: int | None = None


class AcceptBody(BaseModel):
    password: str
    name: str = ""


class QuotaBody(BaseModel):
    member_id: int
    amount: float
    idempotency_key: str
    remark: str = ""
    period: str = ""
    direction: str = "add"


class QuotaBatchBody(BaseModel):
    member_ids: list[int] = Field(default_factory=list)
    amount: float
    idempotency_key: str
    remark: str = ""
    period: str = ""
    direction: str = "add"


class SharedRuleBody(BaseModel):
    word: str
    category: str
    description: str = ""


class PhraseBody(BaseModel):
    text: str = ""
    category: str = ""
    source: str = "口播"


class CompanyRuleBody(BaseModel):
    tenant_id: int | None = None
    categories: list[str] = Field(default_factory=list)
    phrases: list[PhraseBody] = Field(default_factory=list)
    ignore_phrases: list[str] = Field(default_factory=list)
    note: str = ""


class RuleChangeBody(BaseModel):
    op: str = ""
    target: str = ""
    item_id: str = ""
    before: dict | None = None
    after: dict | None = None


class RuleChangesBody(BaseModel):
    changes: list[RuleChangeBody] = Field(default_factory=list)


class ReviewBody(BaseModel):
    remark: str = ""
    force: bool = False


class ReviewBatchBody(BaseModel):
    ids: list[int] = Field(default_factory=list)
    remark: str = ""


class SettingsBody(BaseModel):
    relay_base_url: str
    relay_gateway_url: str
    group_name: str
    group_id: str = ""
    backend_mode_enabled: bool = False
    registration_enabled: bool = False
    email_verify_ok: bool = True


class BindBody(BaseModel):
    email: str
    relay_user_id: str
    device_name: str = ""
    client_version: str = ""


def _issue(db: Session, member: Member, response: Response, session_expires_at: datetime | None = None) -> dict:
    access = new_access_token(member_id=member.id, role=member.role, tenant_id=member.tenant_id)
    refresh = new_refresh_value()
    db.add(
        SessionToken(
            member_id=member.id,
            token_hash=sha256_text(refresh),
            expires_at=session_expires_at or (utcnow() + timedelta(days=7)),
        )
    )
    db.commit()
    response.set_cookie(
        "evc_admin_access",
        access,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=12 * 3600,
    )
    user = member_brief(db, member) or {}
    user["pending_rules"] = pending_company_rules(db, member)
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer", "user": user}


def _clear_cookie(response: Response) -> None:
    response.delete_cookie("evc_admin_access", path="/")


@router.get("/health")
def health() -> dict:
    return {"ok": True, "service": "evc-admin"}


def _login_error(exc: auth_relay.RelayLoginError) -> HTTPException:
    status = exc.status if 400 <= exc.status <= 599 else 502
    if exc.message == "邮箱或密码不正确":
        status = 401
    return HTTPException(status_code=status, detail=exc.message)


def _relay_user_id(profile: dict) -> str:
    for key in ("id", "user_id"):
        value = profile.get(key)
        if isinstance(value, bool) or value is None:
            continue
        text = str(value).strip()
        if text:
            return text[:40]
    return ""


def _prepare_member(db: Session, email: str, profile: dict) -> Member:
    member = db.query(Member).filter(Member.email == email).one_or_none()
    relay_id = _relay_user_id(profile)
    if email == auth_relay.SUPER_ADMIN_EMAIL:
        created = member is None
        previous = None if member is None else (member.role, member.tenant_id, member.status, member.deleted_at)
        if member is None:
            member = Member(
                tenant_id=None,
                email=email,
                name="总管理员",
                role="platform_admin",
                password_hash="",
                relay_user_id=relay_id,
                status="active",
            )
            db.add(member)
        else:
            member.role = "platform_admin"
            member.tenant_id = None
            member.status = "active"
            member.deleted_at = None
            if relay_id:
                member.relay_user_id = relay_id
            if not (member.name or "").strip():
                member.name = "总管理员"
        db.flush()
        if created or previous != ("platform_admin", None, "active", None):
            audit(db, member, "auth.super_admin", email, "确认总管理员")
        return member
    if member is None or member.deleted_at is not None:
        raise HTTPException(status_code=403, detail="这个账号没有后台权限")
    if relay_id and not member.relay_user_id:
        member.relay_user_id = relay_id
    return member


def _ensure_can_enter(db: Session, member: Member) -> None:
    if member.status != "active":
        raise HTTPException(status_code=403, detail="账号已停用")
    if member.tenant_id is not None:
        tenant = db.get(Tenant, member.tenant_id)
        if tenant is None or tenant.status != "active":
            raise HTTPException(status_code=403, detail="公司已停用")


def _session_from_relay(db: Session, response: Response, email: str, data: dict) -> dict:
    if not str(data.get("access_token") or "").strip():
        raise HTTPException(status_code=502, detail="服务没有返回登录凭证")
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    relay_email = str(user.get("email") or "").strip().lower()
    if relay_email:
        try:
            email = auth_relay.normalize_email(relay_email)
        except auth_relay.RelayLoginError:
            pass
    member = _prepare_member(db, email, user)
    _ensure_can_enter(db, member)
    apply_credentials(
        member,
        {
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token"),
            "expires_in": data.get("expires_in"),
        },
    )
    db.commit()
    return _issue(db, member, response)


@router.post("/auth/login")
def login(body: LoginBody, response: Response, db: Session = Depends(get_db)) -> dict:
    try:
        email = auth_relay.normalize_email(body.email)
    except auth_relay.RelayLoginError as exc:
        raise _login_error(exc) from exc
    if not body.password:
        raise HTTPException(status_code=400, detail="请填写密码")
    try:
        data = auth_relay.login_password(email, body.password)
    except auth_relay.RelayLoginError as exc:
        raise _login_error(exc) from exc
    if data.get("requires_2fa"):
        temp = str(data.get("temp_token") or "").strip()
        if not temp:
            raise HTTPException(status_code=502, detail="这个账号开启了两步验证，请重新登录")
        return {
            "requires_2fa": True,
            "challenge": auth_relay.remember_2fa(email, temp),
            "email_masked": str(data.get("user_email_masked") or ""),
            "message": "请输入身份验证器中的 6 位数字",
        }
    return _session_from_relay(db, response, email, data)


@router.post("/auth/login/2fa")
def login_2fa(body: TotpBody, response: Response, db: Session = Depends(get_db)) -> dict:
    code = body.totp_code.strip()
    if re.fullmatch(r"\d{6}", code) is None:
        raise HTTPException(status_code=400, detail="请输入 6 位数字验证码")
    try:
        temp, email = auth_relay.peek_2fa(body.challenge.strip())
        data = auth_relay.login_totp(temp, code)
    except auth_relay.RelayLoginError as exc:
        raise _login_error(exc) from exc
    if data.get("requires_2fa"):
        raise HTTPException(status_code=400, detail="这个账号开启了两步验证，请重新登录")
    result = _session_from_relay(db, response, email, data)
    auth_relay.drop_2fa(body.challenge.strip())
    return result


@router.post("/auth/sso")
def sso(body: SsoBody, response: Response, db: Session = Depends(get_db)) -> dict:
    """用桌面工具拿到的中转站令牌换后台会话，不再让用户输第二遍密码。"""
    token = body.access_token.strip()
    if not token:
        raise HTTPException(status_code=400, detail="缺少登录凭证")
    try:
        profile = auth_relay.current_account(token)
    except auth_relay.RelayLoginError as exc:
        raise _login_error(exc) from exc
    email = str(profile.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=502, detail="服务没有返回账号邮箱")
    member = _prepare_member(db, email, profile)
    _ensure_can_enter(db, member)
    apply_credentials(
        member,
        {
            "access_token": token,
            "refresh_token": body.refresh_token,
            "expires_in": body.expires_in,
        },
    )
    db.commit()
    return _issue(db, member, response)


@router.post("/account/image-group")
def ensure_image_group(body: ImageGroupBody, db: Session = Depends(get_db)) -> dict:
    """老账号缺生图专组时，由本服务用管理密钥追加。响应里只有是否完成，没有密钥。"""
    from admin_app.relay import grant_member_image_group

    token = body.access_token.strip()
    if not token:
        raise HTTPException(status_code=401, detail="缺少登录凭证")
    try:
        profile = auth_relay.current_account(token)
    except auth_relay.RelayLoginError as exc:
        raise _login_error(exc) from exc
    email = str(profile.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=502, detail="服务没有返回账号邮箱")
    member = db.query(Member).filter(Member.email == email).one_or_none()
    if member is None or member.deleted_at is not None:
        raise HTTPException(status_code=403, detail="这个账号没有后台权限")
    _ensure_can_enter(db, member)
    hint = ""
    for key in ("id", "user_id"):
        value = profile.get(key)
        if isinstance(value, bool) or value is None:
            continue
        hint = str(value).strip()
        if hint:
            break
    ok = grant_member_image_group(db, member, user_id_hint=hint)
    return {"ok": bool(ok)}


@router.post("/auth/refresh")
def refresh(body: RefreshBody, response: Response, db: Session = Depends(get_db)) -> dict:

    stored = (
        db.query(SessionToken)
        .filter(SessionToken.token_hash == sha256_text(body.refresh_token or ""))
        .one_or_none()
    )
    if stored is None or stored.revoked_at is not None or stored.expires_at < utcnow():
        raise HTTPException(status_code=401, detail="登录已失效")
    member = db.get(Member, stored.member_id)
    if member is None or member.status != "active":
        raise HTTPException(status_code=401, detail="请先登录")
    deadline = stored.expires_at
    stored.revoked_at = utcnow()
    db.commit()
    return _issue(db, member, response, deadline)


@router.post("/auth/logout")
def logout(body: RefreshBody, response: Response, db: Session = Depends(get_db)) -> dict:
    stored = (
        db.query(SessionToken)
        .filter(SessionToken.token_hash == sha256_text(body.refresh_token or ""))
        .one_or_none()
    )
    if stored is not None and stored.revoked_at is None:
        stored.revoked_at = utcnow()
        db.commit()
    _clear_cookie(response)
    return {"ok": True}


def _me_body(db: Session, user: Member) -> dict:
    body = member_brief(db, user) or {}
    body["pending_rules"] = pending_company_rules(db, user)
    body["relay_live"] = relay_mode() == "remote"
    return body


@router.get("/auth/me")
def me(user: Member = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    return _me_body(db, user)


@router.put("/auth/profile")
def update_profile(
    body: ProfileBody,
    request: Request,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """只改当前登录用户自己的姓名。姓名存在本机，不写到中转站的用户名。"""
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="请填写姓名")
    if len(name) > 40:
        raise HTTPException(status_code=400, detail="姓名最多 40 个字")
    previous = user.name
    if name != previous:
        user.name = name
        audit(
            db,
            user,
            "profile.name",
            user.email,
            f"把姓名从「{previous}」改成「{name}」",
            before={"name": previous},
            after={"name": name},
            ip=client_ip(request),
        )
        db.commit()
    return _me_body(db, user)


def _relay_password(db: Session, user: Member, old: str, new: str) -> bool:
    """用当前密码核对中转站，改掉登录密码，再用新密码换令牌。返回是否换到了新令牌。"""
    try:
        data = auth_relay.login_password(user.email, old)
    except auth_relay.RelayLoginError as exc:
        if exc.message == "邮箱或密码不正确":
            raise HTTPException(status_code=400, detail="当前密码不正确") from exc
        raise _login_error(exc) from exc
    token = ""
    if not data.get("requires_2fa"):
        token = str(data.get("access_token") or "").strip()
    if not token:
        token = str(user.relay_access_token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="请重新登录后再修改密码")
    try:
        auth_relay.change_password(token, old, new)
    except auth_relay.RelayLoginError as exc:
        if exc.message in {"邮箱或密码不正确", "当前密码不正确"}:
            raise HTTPException(status_code=400, detail="当前密码不正确") from exc
        if exc.status in {401, 403}:
            raise HTTPException(status_code=400, detail="请重新登录后再修改密码") from exc
        raise _login_error(exc) from exc
    try:
        fresh = auth_relay.login_password(user.email, new)
    except auth_relay.RelayLoginError:
        fresh = {}
    if fresh.get("access_token") and not fresh.get("requires_2fa"):
        apply_credentials(
            user,
            {
                "access_token": fresh.get("access_token"),
                "refresh_token": fresh.get("refresh_token"),
                "expires_in": fresh.get("expires_in"),
            },
        )
        return True
    return False


@router.put("/auth/password")
def update_password(
    body: PasswordBody,
    request: Request,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """改当前账号的登录密码。已接中转站时改的是登录密码，本机演示则改本地口令。"""
    old = body.old_password
    new = body.new_password
    if not old:
        raise HTTPException(status_code=400, detail="请填写当前密码")
    if len(new) < 8 or len(new) > 72:
        raise HTTPException(status_code=400, detail="密码需要 8 到 72 位")
    if old == new:
        raise HTTPException(status_code=400, detail="新密码不能和当前密码相同")
    if relay_mode() == "remote":
        refreshed = _relay_password(db, user, old, new)
    elif user.password_hash and verify_password(old, user.password_hash):
        refreshed = True
    elif user.password_hash:
        raise HTTPException(status_code=400, detail="当前密码不正确")
    else:
        raise HTTPException(status_code=400, detail="当前环境不能修改登录密码")
    user.password_hash = hash_password(new)
    audit(
        db,
        user,
        "profile.password",
        user.email,
        "修改了登录密码",
        ip=client_ip(request),
    )
    db.commit()
    return {"ok": True, "relay_refreshed": refreshed}


@router.get("/dashboard")
def dashboard(
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    target = resolve_tenant(user, tenant_id) if user.role != "member" else user.tenant_id
    if user.role == "platform_admin" and tenant_id is None:
        tenant_ids = [row.id for row in db.query(Tenant.id).all()]
        member_ids = None
    elif user.role == "member":
        tenant_ids = [user.tenant_id] if user.tenant_id else []
        member_ids = [user.id]
    else:
        tenant_ids = [target] if target else []
        member_ids = visible_member_ids(db, user, target)
    report = reconcile(db, tenant_ids)
    if user.role == "member":
        own = db.get(Member, user.id)
        report = {
            "ok": True,
            "balance": member_dict(db, own)["balance"] if own else 0,
            "month_cost": member_dict(db, own)["month_cost"] if own else 0,
            "cumulative_cost": member_dict(db, own)["lifetime_cost"] if own else 0,
            "allocated": 0,
            "pool_remaining": 0,
            "previous_month_cost": 0,
            "overdraft": bool(own and (own.balance_cents < 0 or own.overdraft)),
            "overdraft_members": [own.name] if own and (own.balance_cents < 0 or own.overdraft) else [],
            "tenants": [],
        }
    audits = db.query(AuditLog)
    if user.role == "tenant_admin":
        audits = audits.filter(AuditLog.tenant_id == user.tenant_id)
    elif user.role == "member":
        audits = audits.filter(AuditLog.actor_id == user.id)
    recent = audits.order_by(AuditLog.created_at.desc()).limit(6).all()
    return {
        "reconcile": report,
        "trend": trend(db, member_ids),
        "recent": [audit_dict(db, row) for row in recent],
    }


@router.get("/overview/consumption")
def overview_consumption(
    start: date | None = None,
    end: date | None = None,
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    return consumption_report(db, user, start, end, tenant_id)


@router.get("/tenants")
def list_tenants(user: Member = Depends(require("tenant.manage")), db: Session = Depends(get_db)) -> list:
    rows = db.query(Tenant).order_by(Tenant.id).all()
    return [tenant_dict(db, row) for row in rows]


@router.post("/tenants")
def post_tenant(
    body: TenantBody,
    request: Request,
    user: Member = Depends(require("tenant.manage")),
    db: Session = Depends(get_db),
) -> dict:
    tenant, member, linked = create_tenant(
        db,
        user,
        name=body.name,
        admin_email=body.admin_email,
        admin_name=body.admin_name,
        admin_password=body.admin_password,
        seats=body.seats,
        ip=client_ip(request),
    )
    return {
        "tenant": tenant_dict(db, tenant),
        "admin": member_dict(db, member),
        "linked_existing": linked,
    }


@router.put("/tenants/{tenant_id}/status")
def put_tenant_status(
    tenant_id: int,
    body: StatusBody,
    request: Request,
    user: Member = Depends(require("tenant.manage")),
    db: Session = Depends(get_db),
) -> dict:
    tenant = set_tenant_status(
        db,
        user,
        tenant_id,
        body.status,
        disable_members=body.disable_members,
        ip=client_ip(request),
    )
    return tenant_dict(db, tenant)


@router.get("/members")
def list_members(
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> list:
    if user.role == "member":
        return [member_dict(db, user)]
    target = resolve_tenant(user, tenant_id)
    query = db.query(Member).filter(Member.deleted_at.is_(None), Member.role != "platform_admin")
    if target is not None:
        query = query.filter(Member.tenant_id == target)
    return [member_dict(db, row) for row in query.order_by(Member.id).all()]


@router.post("/members/invite")
def post_invite(
    body: InviteBody,
    request: Request,
    user: Member = Depends(require("member.manage")),
    db: Session = Depends(get_db),
) -> dict:
    row, token = invite_member(
        db,
        user,
        email=body.email,
        name=body.name,
        role=body.role,
        tenant_id=body.tenant_id,
        initial_amount=body.initial_amount,
        ip=client_ip(request),
    )
    tenant = db.get(Tenant, row.tenant_id)
    payload = invite_dict(row, tenant.name if tenant else "")
    payload["invite_token"] = token
    return payload


@router.post("/members")
def post_member(
    body: CreateMemberBody,
    request: Request,
    user: Member = Depends(require("member.manage")),
    db: Session = Depends(get_db),
) -> dict:
    member, linked = create_member(
        db,
        user,
        email=body.email,
        name=body.name,
        password=body.password,
        role=body.role,
        tenant_id=body.tenant_id,
        ip=client_ip(request),
    )
    payload = member_dict(db, member)
    payload["linked_existing"] = linked
    return payload


@router.get("/invites")
def list_invites(
    tenant_id: int | None = None,
    user: Member = Depends(require("member.manage")),
    db: Session = Depends(get_db),
) -> list:
    target = resolve_tenant(user, tenant_id)
    query = db.query(Invite).filter(Invite.used_at.is_(None))
    if target is not None:
        query = query.filter(Invite.tenant_id == target)
    rows = query.order_by(Invite.id.desc()).all()
    names = {row.id: row.name for row in db.query(Tenant).all()}
    return [invite_dict(row, names.get(row.tenant_id, "")) for row in rows]


@router.post("/invites/{token}/accept")
def post_accept(token: str, body: AcceptBody, db: Session = Depends(get_db)) -> dict:
    member, warning, linked = accept_invite(db, token, body.password, body.name)
    return {"member": member_dict(db, member), "warning": warning, "linked_existing": linked}


@router.post("/members/{member_id}/disable")
def post_disable(
    member_id: int,
    request: Request,
    user: Member = Depends(require("member.manage")),
    db: Session = Depends(get_db),
) -> dict:
    member = disable_member(db, user, member_id, ip=client_ip(request))
    return member_dict(db, member)


@router.post("/members/{member_id}/enable")
def post_enable(
    member_id: int,
    request: Request,
    user: Member = Depends(require("member.manage")),
    db: Session = Depends(get_db),
) -> dict:
    member = enable_member(db, user, member_id, ip=client_ip(request))
    return member_dict(db, member)


@router.get("/members/{member_id}/devices")
def list_devices(
    member_id: int,
    user: Member = Depends(require("member.manage")),
    db: Session = Depends(get_db),
) -> list:
    member = db.get(Member, member_id)
    if member is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="成员不存在")
    resolve_tenant(user, member.tenant_id)
    rows = db.query(Device).filter(Device.member_id == member_id).order_by(Device.id).all()
    return [device_dict(row) for row in rows]


@router.post("/devices/{device_id}/revoke")
def post_revoke(
    device_id: int,
    request: Request,
    user: Member = Depends(require("member.manage")),
    db: Session = Depends(get_db),
) -> dict:
    device = revoke_device(db, user, device_id, ip=client_ip(request))
    return device_dict(device)


@router.post("/devices/bind")
def post_bind(body: BindBody, db: Session = Depends(get_db)) -> dict:
    raw, member, device = bind_device(
        db,
        email=body.email,
        relay_user_id=body.relay_user_id,
        device_name=body.device_name,
        client_version=body.client_version,
    )
    return {"member_token": raw, "member_id": member.id, "device": device_dict(device)}


@router.get("/quotas/summary")
def quota_summary(
    tenant_id: int | None = None,
    user: Member = Depends(require("quota.allocate")),
    db: Session = Depends(get_db),
) -> dict:
    target = resolve_tenant(user, tenant_id)
    ids = [target] if target is not None else [row.id for row in db.query(Tenant.id).filter(Tenant.status == "active")]
    if target is None and user.role != "platform_admin":
        ids = [user.tenant_id] if user.tenant_id else []
    report = reconcile(db, ids)
    report["tenant_id"] = target
    return report


@router.get("/quotas/records")
def quota_records(
    tenant_id: int | None = None,
    user: Member = Depends(require("quota.allocate")),
    db: Session = Depends(get_db),
) -> list:
    target = resolve_tenant(user, tenant_id)
    query = db.query(QuotaAllocation)
    if target is not None:
        query = query.filter(QuotaAllocation.tenant_id == target)
    elif user.role != "platform_admin":
        query = query.filter(QuotaAllocation.tenant_id == user.tenant_id)
    rows = query.order_by(QuotaAllocation.id.desc()).limit(100).all()
    return [quota_dict(db, row) for row in rows]


@router.post("/quotas/allocate")
def post_quota(
    body: QuotaBody,
    request: Request,
    user: Member = Depends(require("quota.allocate")),
    db: Session = Depends(get_db),
) -> dict:
    row = allocate(
        db,
        user,
        member_id=body.member_id,
        amount=body.amount,
        idempotency_key=body.idempotency_key,
        remark=body.remark,
        period=body.period,
        direction=body.direction,
        ip=client_ip(request),
    )
    return quota_dict(db, row)


@router.post("/quotas/allocate-batch")
def post_quota_batch(
    body: QuotaBatchBody,
    request: Request,
    user: Member = Depends(require("quota.allocate")),
    db: Session = Depends(get_db),
) -> dict:
    rows = allocate_batch(
        db,
        user,
        member_ids=body.member_ids,
        amount=body.amount,
        idempotency_key=body.idempotency_key,
        remark=body.remark,
        period=body.period,
        direction=body.direction,
        ip=client_ip(request),
    )
    results = []
    succeeded = 0
    for member_id, row, detail in rows:
        if row is not None and not detail:
            succeeded += 1
            record = quota_dict(db, row)
            results.append(
                {
                    "member_id": record["member_id"],
                    "member_name": record["member_name"],
                    "ok": True,
                    "detail": "",
                    "record": record,
                }
            )
            continue
        member = db.get(Member, member_id)
        results.append(
            {
                "member_id": member_id,
                "member_name": member.name if member else "",
                "ok": False,
                "detail": detail or "额度操作失败，请稍后再试",
                "record": None,
            }
        )
    return {"succeeded": succeeded, "failed": len(results) - succeeded, "results": results}


@router.get("/relay/status")
def relay_status(
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    return relay_report(db, user, tenant_id)


@router.post("/relay/sync")
def relay_sync(
    request: Request,
    tenant_id: int | None = None,
    user: Member = Depends(require("quota.allocate")),
    db: Session = Depends(get_db),
) -> dict:
    return sync_relay(db, user, tenant_id, ip=client_ip(request))


def _shared_actor(request: Request, db: Session) -> Member:
    """管理后台令牌或工具端的中转站令牌都可以。令牌本身不写进错误信息。"""
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not token:
        token = request.cookies.get("evc_admin_access", "")
    if not token:
        raise HTTPException(status_code=401, detail="请先登录")
    try:
        payload = decode_token(token)
    except Exception:
        payload = None
    if isinstance(payload, dict) and payload.get("typ") in ("access", "member"):
        return current_user(request, db)
    try:
        profile = auth_relay.current_account(token)
    except auth_relay.RelayLoginError as exc:
        raise HTTPException(status_code=401, detail=exc.message) from exc
    email = str(profile.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="请先登录")
    member = db.query(Member).filter(Member.email == email, Member.deleted_at.is_(None)).one_or_none()
    if member is None or member.status != "active":
        raise HTTPException(status_code=403, detail="这个账号没有后台权限")
    if member.tenant_id is not None:
        tenant = db.get(Tenant, member.tenant_id)
        if tenant is None or tenant.status != "active":
            raise HTTPException(status_code=403, detail="公司已停用")
    return member


@router.post("/shared-rules")
def post_shared_rule(
    body: SharedRuleBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    row = submit_shared_rule(
        db,
        actor,
        word=body.word,
        category=body.category,
        description=body.description,
        ip=client_ip(request),
    )
    return shared_rule_dict(db, row)


@router.get("/shared-rules/mine")
def get_own_shared_rules(request: Request, db: Session = Depends(get_db)) -> list:
    actor = _shared_actor(request, db)
    return [shared_rule_dict(db, row) for row in list_own_shared_rules(db, actor)]


@router.get("/shared-rules/approved")
def get_approved_shared_rules(request: Request, db: Session = Depends(get_db)) -> list:
    actor = _shared_actor(request, db)
    return [shared_rule_dict(db, row) for row in list_approved_shared_rules(db, actor)]


@router.get("/shared-rules/pending")
def get_pending_shared_rules(request: Request, db: Session = Depends(get_db)) -> list:
    actor = _shared_actor(request, db)
    return [shared_rule_dict(db, row) for row in list_pending_shared_rules(db, actor)]


@router.post("/shared-rules/{rule_id}/approve")
def post_shared_approve(
    rule_id: int,
    body: ReviewBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    row = approve_shared_rule(
        db,
        actor,
        rule_id,
        comment=body.remark,
        ip=client_ip(request),
    )
    return shared_rule_dict(db, row)


@router.post("/shared-rules/{rule_id}/reject")
def post_shared_reject(
    rule_id: int,
    body: ReviewBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    row = reject_shared_rule(db, actor, rule_id, comment=body.remark, ip=client_ip(request))
    return shared_rule_dict(db, row)


def _phrase_payload(body: CompanyRuleBody) -> list[dict]:
    return [item.model_dump() for item in body.phrases]


@router.get("/company-rules")
def get_company_rules(
    request: Request,
    tenant_id: int | None = None,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    row = read_company_rule(db, actor, tenant_id)
    return document_dict(row)


@router.put("/company-rules")
def put_company_rules(
    body: CompanyRuleBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    row = update_company_rule(
        db,
        actor,
        tenant_id=body.tenant_id,
        categories=body.categories,
        phrases=_phrase_payload(body),
        ignore_phrases=body.ignore_phrases,
        note=body.note,
        ip=client_ip(request),
    )
    return document_dict(row)


@router.post("/company-rules/submissions")
def post_company_rule_submission(
    body: RuleChangesBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    rows = submit_company_rule(
        db,
        actor,
        [item.model_dump() for item in body.changes],
        ip=client_ip(request),
    )
    return {"submitted": len(rows), "items": [company_submission_dict(db, row) for row in rows]}


@router.get("/company-rules/submissions/mine")
def get_own_company_rule_submissions(request: Request, db: Session = Depends(get_db)) -> list:
    actor = _shared_actor(request, db)
    return [company_submission_dict(db, row) for row in list_own_submissions(db, actor)]


@router.get("/company-rules/submissions/pending")
def get_pending_company_rule_submissions(request: Request, db: Session = Depends(get_db)) -> list:
    actor = _shared_actor(request, db)
    return [company_submission_dict(db, row) for row in list_pending_submissions(db, actor)]


@router.post("/company-rules/submissions/batch-approve")
def post_company_rule_batch_approve(
    body: ReviewBatchBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    return batch_review_company_rules(
        db,
        actor,
        body.ids,
        action="approve",
        comment=body.remark,
        ip=client_ip(request),
    )


@router.post("/company-rules/submissions/batch-reject")
def post_company_rule_batch_reject(
    body: ReviewBatchBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    return batch_review_company_rules(
        db,
        actor,
        body.ids,
        action="reject",
        comment=body.remark,
        ip=client_ip(request),
    )


@router.post("/company-rules/submissions/{submission_id}/approve")
def post_company_rule_approve(
    submission_id: int,
    body: ReviewBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    row = approve_company_rule(db, actor, submission_id, comment=body.remark, ip=client_ip(request))
    return company_submission_dict(db, row)


@router.post("/company-rules/submissions/{submission_id}/reject")
def post_company_rule_reject(
    submission_id: int,
    body: ReviewBody,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    actor = _shared_actor(request, db)
    row = reject_company_rule(db, actor, submission_id, comment=body.remark, ip=client_ip(request))
    return company_submission_dict(db, row)


@router.get("/usage/summary")
def usage_summary(
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    members = usage_rows(db, user, tenant_id)
    requests = sum(row.month_requests for row in members)
    tokens_in = sum(row.month_input_tokens for row in members)
    tokens_out = sum(row.month_output_tokens for row in members)
    cost = sum(row.month_cost_cents for row in members)
    active = [row for row in members if row.month_cost_cents > 0]
    return {
        "requests": requests,
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "tokens": tokens_in + tokens_out,
        "cost": round(cost / 100, 2),
        "active_members": len(active),
        "average": round((cost / 100) / len(active), 2) if active else 0,
    }


@router.get("/usage/by-member")
def usage_by_member(
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> list:
    members = usage_rows(db, user, tenant_id)
    total = sum(row.month_cost_cents for row in members) or 1
    rows = []
    for member in members:
        shown = member_dict(db, member)
        rows.append(
            {
                "id": member.id,
                "name": member.name,
                "relay_user_id": member.relay_user_id,
                "requests": member.month_requests,
                "tokens": member.month_input_tokens + member.month_output_tokens,
                "cost": shown["month_cost"],
                "share": round(member.month_cost_cents / total, 4),
            }
        )
    return rows


@router.get("/usage/reconcile")
def usage_reconcile(
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    if user.role == "member":
        return dashboard(tenant_id, user, db)["reconcile"]
    target = resolve_tenant(user, tenant_id)
    if user.role == "platform_admin" and target is None:
        ids = [row.id for row in db.query(Tenant.id).all()]
    else:
        ids = [target] if target else []
    return reconcile(db, ids)


@router.get("/usage/export")
def usage_export(
    tenant_id: int | None = None,
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    members = usage_rows(db, user, tenant_id)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["成员", "请求数", "输入 Token", "输出 Token", "消耗（元）"])
    for member in members:
        writer.writerow(
            [
                member.name,
                member.month_requests,
                member.month_input_tokens,
                member.month_output_tokens,
                f"{member.month_cost_cents / 100:.2f}",
            ]
        )
    data = buffer.getvalue().encode("utf-8-sig")
    return StreamingResponse(
        iter([data]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=usage.csv"},
    )


AUDIT_PAGE_SIZES = (20, 50, 100)


@router.get("/audit-logs")
def audit_logs(
    tenant_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20),
    user: Member = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    if page_size not in AUDIT_PAGE_SIZES:
        raise HTTPException(status_code=400, detail="每页条数只能是 20、50 或 100")
    query = db.query(AuditLog)
    if user.role == "member":
        query = query.filter(AuditLog.actor_id == user.id)
    elif user.role == "tenant_admin":
        resolve_tenant(user, tenant_id)
        query = query.filter(AuditLog.tenant_id == user.tenant_id)
    elif tenant_id is not None:
        query = query.filter(AuditLog.tenant_id == tenant_id)
    total = query.count()
    rows = query.order_by(AuditLog.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": [audit_dict(db, row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def _settings_payload(db: Session) -> dict:
    row = db.get(AppSetting, 1)
    env = get_settings()
    backend_on = bool(row.backend_mode_enabled) if row else False
    registration_on = bool(row.registration_enabled) if row else False
    email_ok = bool(row.email_verify_ok) if row else True
    return {
        "relay_base_url": row.relay_base_url if row else env.relay_base_url,
        "relay_gateway_url": row.relay_gateway_url if row else env.relay_gateway_url,
        "group_name": row.group_name if row else env.relay_group_name,
        "group_id": row.group_id if row else env.relay_group_id,
        "admin_key_configured": bool(env.relay_admin_key),
        "backend_mode_enabled": backend_on,
        "registration_enabled": registration_on,
        "email_verify_ok": email_ok,
        "timezone": env.timezone,
        "checks": [
            {
                "key": "backend_mode_enabled",
                "label": "后台模式 backend_mode_enabled",
                "ok": not backend_on,
                "state": "必须关闭" if not backend_on else "当前为开启",
                "detail": "开启时非 admin 登录会直接 403，客户端无法使用。",
            },
            {
                "key": "registration",
                "label": "自助注册 registration",
                "ok": not registration_on,
                "state": "必须关闭" if not registration_on else "当前为开启",
                "detail": "否则员工可自行注册，绕过公司归属。",
            },
            {
                "key": "email_verify",
                "label": "邮箱验证 email_verify",
                "ok": email_ok,
                "state": "管理员建号不受影响" if email_ok else "需要再确认",
                "detail": "建议成员使用真实企业邮箱。",
            },
        ],
    }


@router.get("/settings")
def get_settings_route(user: Member = Depends(require("settings.write")), db: Session = Depends(get_db)) -> dict:
    del user
    return _settings_payload(db)


@router.put("/settings")
def put_settings(
    body: SettingsBody,
    request: Request,
    user: Member = Depends(require("settings.write")),
    db: Session = Depends(get_db),
) -> dict:
    from admin_app.service import audit

    row = db.get(AppSetting, 1)
    if row is None:
        row = AppSetting(id=1)
        db.add(row)
    row.relay_base_url = body.relay_base_url.strip().rstrip("/")
    row.relay_gateway_url = body.relay_gateway_url.strip().rstrip("/")
    row.group_name = body.group_name.strip() or "电商审核专属-bot创建"
    row.group_id = body.group_id.strip()
    row.backend_mode_enabled = body.backend_mode_enabled
    row.registration_enabled = body.registration_enabled
    row.email_verify_ok = body.email_verify_ok
    row.updated_at = utcnow()
    audit(db, user, "settings.update", "relay", "更新接入设置", ip=client_ip(request))
    db.commit()
    return _settings_payload(db)


@router.post("/settings/test")
def test_settings(user: Member = Depends(require("settings.write")), db: Session = Depends(get_db)) -> dict:
    del user
    env = get_settings()
    if not env.relay_admin_key:
        return {"ok": False, "mode": "local", "message": "未配置管理密钥，当前是本地演示，不会请求远端服务。"}
    import httpx

    row = db.get(AppSetting, 1)
    base = (row.relay_base_url if row else env.relay_base_url).rstrip("/")
    try:
        response = httpx.get(
            base + "/admin/users/9223372036854775807/balance-history",
            headers={"x-api-key": env.relay_admin_key, "User-Agent": "evc-admin/0.1.2"},
            timeout=8,
        )
    except httpx.HTTPError:
        return {"ok": False, "mode": "remote", "message": "连不上服务"}
    if response.status_code in (401, 403):
        return {"ok": False, "mode": "remote", "message": "管理密钥无效"}
    if response.status_code == 404:
        return {"ok": True, "mode": "remote", "message": "管理密钥有效，连接正常"}
    if response.status_code >= 400:
        return {"ok": False, "mode": "remote", "message": f"服务返回 HTTP {response.status_code}"}
    return {"ok": True, "mode": "remote", "message": "已连上服务"}


@router.get("/search")
def search(q: str = "", user: Member = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    text = q.strip()
    if not text:
        return {"members": []}
    member_query = db.query(Member).filter((Member.name.contains(text)) | (Member.email.contains(text)))
    if user.role == "member":
        member_query = member_query.filter(Member.id == user.id)
    elif user.role == "tenant_admin":
        member_query = member_query.filter(Member.tenant_id == user.tenant_id)
    return {"members": [member_dict(db, row) for row in member_query.limit(8).all()]}