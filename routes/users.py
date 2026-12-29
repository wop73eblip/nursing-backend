"""護理師帳號管理:GET/POST/PATCH/DELETE /users + 密碼變更/重設 + 排序 + 離職處理。"""
from typing import Optional, List
from datetime import datetime, date as date_type, timedelta
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import (
    get_current_user, require_roles,
    verify_password, get_password_hash,
    ChangePassword, AdminResetPassword,
)
from db import supabase

router = APIRouter()


# ── 操作紀錄:帳號相關動作統一寫入 shift_logs (action=user_create/user_update/...)
# 失敗不致命(不影響主要 CRUD)。nurse_uid 填被操作的 target uid,detail 存細節。
def _write_user_log(
    operator_uid: str,
    operator_role: str,
    action: str,
    target_uid: Optional[str],
    detail: Optional[dict] = None,
) -> None:
    """Bug #7 修法:nurse_uid 與 date 都是 NOT NULL,fallback 用 operator_uid + today,並把 exception 印出不再靜默。"""
    _uid = target_uid or operator_uid
    if not _uid:
        print(f"[USER_LOG] 跳過:target_uid 與 operator_uid 都空,無法寫 shift_logs ({action})", flush=True)
        return
    from datetime import datetime as _dt
    _today = _dt.utcnow().date().isoformat()
    try:
        supabase.table("shift_logs").insert({
            "nurse_uid": _uid,
            "date": _today,
            "changed_by": operator_uid,
            "operator_uid": operator_uid,
            "operator_role": operator_role,
            "action": action,
            "detail": detail or {},
        }).execute()
    except Exception as e:
        print(f"[USER_LOG] shift_logs insert 失敗 action={action}: {e}", flush=True)


class UserCreate(BaseModel):
    uid: str
    password: str
    name: str
    role: str        # nurse, dual, admin, superadmin
    level: str       # leader, second, member
    attr: str        # 輪班屬性
    halftime: bool = False
    admin_staff: bool = False   # 行政人員:可預班但不參與一鍵生成
    is_trainee: bool = False     # 新人:照排班規則排、但不計臨床人數、跟隨導師
    mentor_uid: Optional[str] = None
    note: str = ""
    sort_order: Optional[int] = None


class UserPatch(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    level: Optional[str] = None
    # level_effective_from:若 level=leader/second 且填日期,在排班週期內該日期前視為 member
    # 空字串/None = 整個週期生效(舊行為)。資深到職日、升格日專用
    level_effective_from: Optional[str] = None
    attr: Optional[str] = None
    halftime: Optional[bool] = None
    admin_staff: Optional[bool] = None
    is_trainee: Optional[bool] = None
    mentor_uid: Optional[str] = None
    note: Optional[str] = None
    sort_order: Optional[int] = None


@router.get("/users")
def get_users(current_user: dict = Depends(get_current_user)):
    # 自動清除 30 天前已過期的 level_effective_from(升格日)
    # - 升格日的用處是「排班週期內某日之後才算 second」,過了一個月那人已穩定當 second 就不需要再帶這個欄位
    # - 一次 batch update,避免 UI 一直看到過期資料
    try:
        _threshold = (date_type.today() - timedelta(days=30)).isoformat()
        supabase.table("users").update({"level_effective_from": None}).lt("level_effective_from", _threshold).execute()
    except Exception:
        pass  # 欄位不存在或其他錯誤,忽略(fallback schema 走下方 except)
    try:
        res = supabase.table("users").select(
            "uid, name, role, level, attr, halftime, admin_staff, is_trainee, mentor_uid, note, sort_order, created_at, terminated_at, level_effective_from"
        ).order("sort_order").order("created_at").execute()
    except Exception:
        # 老 schema 沒有 terminated_at 時 fallback
        try:
            res = supabase.table("users").select(
                "uid, name, role, level, attr, halftime, admin_staff, is_trainee, mentor_uid, note, sort_order, created_at"
            ).order("sort_order").order("created_at").execute()
        except Exception:
            res = supabase.table("users").select(
                "uid, name, role, level, attr, halftime, admin_staff, is_trainee, mentor_uid, note, created_at"
            ).order("created_at").execute()
    return {"users": res.data}


@router.post("/users", status_code=201)
def create_user(
    user: UserCreate,
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    if user.role == "superadmin" and current_user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="只有超級管理員可新增超級管理員帳號")

    # 帳號統一轉大寫儲存,登入與唯一性檢查皆大小寫不敏感
    uid_new = (user.uid or "").strip().upper()
    if not uid_new:
        raise HTTPException(status_code=400, detail="帳號 UID 不可為空")
    all_uids = supabase.table("users").select("uid").execute()
    dup = next((u for u in (all_uids.data or []) if (u.get("uid") or "").lower() == uid_new.lower()), None)
    if dup:
        raise HTTPException(status_code=400, detail=f"此帳號 UID 已存在({dup['uid']},不分大小寫)")

    if user.sort_order is None:
        cnt = supabase.table("users").select("uid", count="exact").execute()
        sort_order = (cnt.count or 0) + 1
    else:
        sort_order = user.sort_order

    supabase.table("users").insert({
        "uid": uid_new,
        "password_hash": get_password_hash(user.password),
        "name": user.name,
        "role": user.role,
        "level": user.level,
        "attr": user.attr,
        "halftime": user.halftime,
        "admin_staff": user.admin_staff,
        "is_trainee": user.is_trainee,
        "mentor_uid": user.mentor_uid or None,
        "note": user.note,
        "sort_order": sort_order,
    }).execute()
    _write_user_log(
        operator_uid=current_user.get("sub") or "",
        operator_role=current_user.get("role") or "",
        action="user_create",
        target_uid=uid_new,
        detail={
            "name": user.name, "role": user.role, "level": user.level,
            "attr": user.attr, "halftime": user.halftime,
            "admin_staff": user.admin_staff, "is_trainee": user.is_trainee,
            "mentor_uid": user.mentor_uid, "note": user.note,
        },
    )
    return {"message": "帳號建立成功", "uid": uid_new}


@router.patch("/users/{uid}")
def patch_user(
    uid: str,
    body: UserPatch,
    current_user: dict = Depends(get_current_user),
):
    requester = current_user.get("sub")
    requester_role = current_user.get("role")

    if requester != uid and requester_role not in ["admin", "superadmin", "dual"]:
        raise HTTPException(status_code=403, detail="權限不足")

    update_data = body.model_dump(exclude_none=True)
    # level_effective_from 空字串 → NULL(讓前端可清除日期恢復「整期生效」)
    if update_data.get("level_effective_from") == "":
        update_data["level_effective_from"] = None

    # 角色變更權限邏輯
    if "role" in update_data:
        new_role = update_data["role"]
        if requester_role == "superadmin":
            pass
        elif requester_role in ["admin", "dual"]:
            target_res = supabase.table("users").select("role").eq("uid", uid).single().execute()
            target_role = target_res.data.get("role") if target_res.data else None
            if target_role == "superadmin":
                raise HTTPException(status_code=403, detail="無法修改超級管理員帳號")
            if new_role == "superadmin":
                raise HTTPException(status_code=403, detail="只有超級管理員可設定超級管理員角色")
        else:
            raise HTTPException(status_code=403, detail="權限不足")

    if update_data:
        # 讀 before,算 diff
        _before_res = supabase.table("users").select(",".join(update_data.keys())).eq("uid", uid).single().execute()
        _before = _before_res.data or {}
        supabase.table("users").update(update_data).eq("uid", uid).execute()
        _changes = []
        for k, v in update_data.items():
            if _before.get(k) != v:
                _changes.append({"key": k, "before": _before.get(k), "after": v})
        if _changes:
            _write_user_log(
                operator_uid=requester or "",
                operator_role=requester_role or "",
                action="user_update",
                target_uid=uid,
                detail={"changes": _changes},
            )
    return {"message": "更新成功"}


@router.post("/auth/change-password")
def change_password(
    body: ChangePassword,
    current_user: dict = Depends(get_current_user),
):
    uid = current_user.get("sub")
    res = supabase.table("users").select("password_hash").eq("uid", uid).single().execute()
    if not res.data or not verify_password(body.old_password, res.data["password_hash"]):
        raise HTTPException(status_code=400, detail="目前密碼不正確")
    if len(body.new_password) < 4:
        raise HTTPException(status_code=400, detail="新密碼至少 4 個字元")
    supabase.table("users").update({
        "password_hash": get_password_hash(body.new_password)
    }).eq("uid", uid).execute()
    return {"message": "密碼已變更"}


@router.post("/users/{uid}/reset-password")
def reset_password(
    uid: str,
    body: AdminResetPassword,
    current_user: dict = Depends(require_roles("admin", "superadmin")),
):
    if len(body.new_password) < 4:
        raise HTTPException(status_code=400, detail="密碼至少 4 個字元")
    supabase.table("users").update({
        "password_hash": get_password_hash(body.new_password)
    }).eq("uid", uid).execute()
    _write_user_log(
        operator_uid=current_user.get("sub") or "",
        operator_role=current_user.get("role") or "",
        action="user_reset_password",
        target_uid=uid,
        detail={},  # 不記密碼內容
    )
    return {"message": "密碼已重設"}


@router.delete("/users/{uid}")
def delete_user(
    uid: str,
    current_user: dict = Depends(require_roles("admin", "superadmin")),
):
    if uid == current_user.get("sub"):
        raise HTTPException(status_code=400, detail="無法刪除自己的帳號")
    # 先讀 target 資料做 log 備份
    _snap = supabase.table("users").select("name, role, level").eq("uid", uid).single().execute()
    supabase.table("users").delete().eq("uid", uid).execute()
    _write_user_log(
        operator_uid=current_user.get("sub") or "",
        operator_role=current_user.get("role") or "",
        action="user_delete",
        target_uid=uid,
        detail=_snap.data or {},
    )
    return {"message": "帳號已刪除"}


@router.post("/users/reorder")
def reorder_users(
    order: List[str],
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    for i, uid in enumerate(order):
        supabase.table("users").update({"sort_order": i}).eq("uid", uid).execute()
    _write_user_log(
        operator_uid=current_user.get("sub") or "",
        operator_role=current_user.get("role") or "",
        action="user_reorder",
        target_uid=None,
        detail={"order": order, "count": len(order)},
    )
    return {"message": "排序已更新"}


# ─── 離職處理 ──────────────────────────────────────────────────
class TerminateUpdate(BaseModel):
    terminated_at: Optional[str] = None   # ISO YYYY-MM-DD;None/空字串 = 取消離職(回復在職)


@router.post("/users/{uid}/terminate")
def terminate_user(
    uid: str,
    body: TerminateUpdate,
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """設定護理師最後上班日(terminated_at)。

    行為:
    1. 更新 users.terminated_at
    2. 若有值:cascade delete shifts (date > terminated_at)、含已確認。每筆寫 shift_logs
       action="terminate_cascade", from_shift=原班別, shift=None
    3. 若 None/空:直接清除 terminated_at(取消離職,無 cascade)
    """
    operator_uid = current_user.get("sub")
    operator_role = current_user.get("role")

    # 驗證帳號存在
    target_res = supabase.table("users").select("uid, name, role").eq("uid", uid).single().execute()
    if not target_res.data:
        raise HTTPException(status_code=404, detail="帳號不存在")
    if target_res.data.get("role") not in ("nurse", "dual"):
        raise HTTPException(status_code=400, detail="僅能對護理師/兼職帳號設定離職日")

    term_str = (body.terminated_at or "").strip() or None
    term_date: Optional[date_type] = None
    if term_str:
        try:
            term_date = date_type.fromisoformat(term_str)
        except ValueError:
            raise HTTPException(status_code=400, detail="日期格式錯誤,應為 YYYY-MM-DD")

    # 1. 更新 terminated_at 欄位
    try:
        supabase.table("users").update({"terminated_at": term_str}).eq("uid", uid).execute()
    except Exception as e:
        # 常見原因:column 不存在。提示用戶執行 SQL
        err_msg = str(e)
        if "terminated_at" in err_msg.lower() or "column" in err_msg.lower():
            raise HTTPException(
                status_code=500,
                detail="users 表缺少 terminated_at 欄位。請在 Supabase SQL Editor 執行: ALTER TABLE users ADD COLUMN terminated_at DATE;"
            )
        raise HTTPException(status_code=500, detail=f"更新失敗: {err_msg[:200]}")

    # 2. cascade delete(僅在設定離職日時)
    deleted_count = 0
    log_error: Optional[str] = None
    if term_date:
        try:
            # 讀取「離職日之後」的 shifts(含已確認)
            res = supabase.table("shifts").select("id, date, shift").eq("nurse_uid", uid) \
                .gt("date", term_date.isoformat()).execute()
            to_delete = res.data or []
            deleted_count = len(to_delete)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"讀取 shifts 失敗: {str(e)[:200]}")

        if to_delete:
            # 批次寫 shift_logs(失敗不致命;原班寫 from_shift,shift_logs 沒有 before_shift 欄位)
            try:
                supabase.table("shift_logs").insert([{
                    "nurse_uid": uid,
                    "date": r["date"],
                    "from_shift": r.get("shift"),
                    "to_shift": None,
                    "shift": None,
                    "changed_by": operator_uid,
                    "operator_uid": operator_uid,
                    "operator_role": operator_role,
                    "action": "terminate_cascade",
                } for r in to_delete]).execute()
            except Exception as e:
                log_error = str(e)[:150]
            # 刪除 shifts
            try:
                supabase.table("shifts").delete().eq("nurse_uid", uid) \
                    .gt("date", term_date.isoformat()).execute()
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"刪除 shifts 失敗: {str(e)[:200]}")

    return {
        "message": "離職日已設定" if term_date else "已取消離職狀態",
        "terminated_at": term_str,
        "deleted_shifts": deleted_count,
        "log_warning": log_error,   # 若有 log 寫入失敗(非致命),回傳供前端提示
    }
