"""排班表 CRUD + 週期維護 endpoints。

CRUD:
- GET  /schedule
- POST /schedule/shift          單格
- POST /schedule/shifts/batch   批次
- POST /schedule/confirm        確認
- POST /schedule/unconfirm      取消確認

週期維護(清除類,不可還原):
- POST /schedule/clear-unconfirmed 清週期內未確認(含 CP-SAT 與人員未確認填寫)
- POST /schedule/clear-cycle      清週期內全部(含已/未確認、CP-SAT)
- POST /schedule/clear-generated  清週期內 CP-SAT 生成(靠 last_generated_keys)
- POST /schedule/purge-old        清往前 15 個月以外所有班表
"""
from datetime import datetime, date as date_type, timedelta
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import get_current_user, require_roles
from db import supabase

router = APIRouter()


# ── Pydantic
class ShiftUpdate(BaseModel):
    nurse_uid: str
    date: str
    shift: Optional[str] = None


class ShiftBatchItem(BaseModel):
    nurse_uid: str
    date: str
    shift: Optional[str] = None


# ── CRUD Endpoints
@router.get("/schedule")
def get_schedule(
    year: int,
    month: int,
    current_user: dict = Depends(get_current_user),
):
    start = f"{year}-{month:02d}-01"
    end = f"{year+1}-01-01" if month == 12 else f"{year}-{month+1:02d}-01"
    res = supabase.table("shifts").select("*").gte("date", start).lt("date", end).execute()
    return {"schedule": res.data}


@router.post("/schedule/shift")
def update_shift(
    update: ShiftUpdate,
    current_user: dict = Depends(get_current_user),
):
    role = current_user.get("role")
    uid = current_user.get("sub")

    if role == "nurse" and update.nurse_uid != uid:
        raise HTTPException(status_code=403, detail="只能修改自己的預班")

    existing = supabase.table("shifts").select("id, shift").eq("nurse_uid", update.nurse_uid).eq("date", update.date).execute()
    before_shift = existing.data[0].get("shift") if existing.data else None

    if existing.data:
        supabase.table("shifts").update({
            "shift": update.shift,
            "confirmed": False,
            "updated_by": uid,
            "updated_at": datetime.utcnow().isoformat(),
        }).eq("nurse_uid", update.nurse_uid).eq("date", update.date).execute()
    else:
        supabase.table("shifts").insert({
            "code": f"{update.nurse_uid}_{update.date}",
            "label": update.shift or "",
            "nurse_uid": update.nurse_uid,
            "date": update.date,
            "shift": update.shift,
            "confirmed": False,
            "updated_by": uid,
        }).execute()

    try:
        supabase.table("shift_logs").insert({
            "nurse_uid": update.nurse_uid,
            "date": update.date,
            "from_shift": before_shift,
            "to_shift": update.shift,
            "shift": update.shift,
            "changed_by": uid,
            "operator_uid": uid,
            "operator_role": role,
            "action": "edit",
        }).execute()
    except Exception as e:
        print(f"[SHIFT_LOG] 單格紀錄寫入失敗: {str(e)[:200]}", flush=True)

    return {"message": "班別更新成功"}


@router.post("/schedule/shifts/batch")
def batch_update_shifts(
    updates: List[ShiftBatchItem],
    current_user: dict = Depends(get_current_user),
):
    """批次寫入多格班別(一次 API 呼叫取代多次單格呼叫)"""
    if not updates:
        return {"message": "無資料", "updated": 0}

    role = current_user.get("role")
    uid  = current_user.get("sub")

    if role == "nurse":
        if any(u.nurse_uid != uid for u in updates):
            raise HTTPException(status_code=403, detail="只能修改自己的預班")

    pairs = [(u.nurse_uid, u.date) for u in updates]
    existing_keys: set[str] = set()
    old_shifts: dict[str, Optional[str]] = {}   # key = f"{uid}_{date}" → 原 shift
    nurse_uids = list({p[0] for p in pairs})
    min_date = min(p[1] for p in pairs)
    max_date = max(p[1] for p in pairs)
    res = supabase.table("shifts").select("nurse_uid, date, shift") \
        .in_("nurse_uid", nurse_uids) \
        .gte("date", min_date).lte("date", max_date).execute()
    for r in (res.data or []):
        k = f"{r['nurse_uid']}_{r['date']}"
        existing_keys.add(k)
        old_shifts[k] = r.get("shift")

    to_insert, to_update_clear, to_update_set = [], [], []
    for u in updates:
        key = f"{u.nurse_uid}_{u.date}"
        if key in existing_keys:
            if u.shift:
                to_update_set.append(u)
            else:
                to_update_clear.append(u)
        else:
            if u.shift:
                to_insert.append(u)

    now = datetime.utcnow().isoformat()

    if to_insert:
        supabase.table("shifts").insert([{
            "code": f"{u.nurse_uid}_{u.date}",
            "label": u.shift or "",
            "nurse_uid": u.nurse_uid,
            "date": u.date,
            "shift": u.shift,
            "confirmed": False,
            "updated_by": uid,
        } for u in to_insert]).execute()

    for u in to_update_set:
        supabase.table("shifts").update({
            "shift": u.shift, "confirmed": False,
            "updated_by": uid, "updated_at": now,
        }).eq("nurse_uid", u.nurse_uid).eq("date", u.date).execute()

    for u in to_update_clear:
        supabase.table("shifts").update({
            "shift": None, "confirmed": False,
            "updated_by": uid, "updated_at": now,
        }).eq("nurse_uid", u.nurse_uid).eq("date", u.date).execute()

    try:
        supabase.table("shift_logs").insert([{
            "nurse_uid": u.nurse_uid, "date": u.date,
            "from_shift": old_shifts.get(f"{u.nurse_uid}_{u.date}"),
            "to_shift": u.shift,
            "shift": u.shift,
            "changed_by": uid, "operator_uid": uid,
            "operator_role": role, "action": "edit",
        } for u in updates]).execute()
    except Exception as e:
        print(f"[SHIFT_LOG] 批次紀錄寫入失敗: {str(e)[:200]}", flush=True)

    total = len(to_insert) + len(to_update_set) + len(to_update_clear)
    return {"message": f"批次更新完成", "updated": total}


@router.post("/schedule/confirm")
def confirm_shifts(
    shifts: List[ShiftUpdate],
    current_user: dict = Depends(get_current_user),
):
    uid = current_user.get("sub")
    role = current_user.get("role")

    if not shifts:
        return {"message": "已確認 0 筆班別"}

    if role == "nurse":
        for s in shifts:
            if s.nurse_uid != uid:
                raise HTTPException(status_code=403, detail="只能確認自己的班別")

    now = datetime.utcnow().isoformat()
    shift_rows = [{
        "code": f"{s.nurse_uid}_{s.date}",
        "label": s.shift or "",
        "nurse_uid": s.nurse_uid,
        "date": s.date,
        "shift": s.shift,
        "confirmed": True,
        "updated_by": uid,
        "updated_at": now,
    } for s in shifts]
    supabase.table("shifts").upsert(shift_rows, on_conflict="code").execute()

    try:
        log_rows = [{
            "nurse_uid": s.nurse_uid, "date": s.date, "shift": s.shift,
            "changed_by": uid, "operator_uid": uid,
            "operator_role": role, "action": "confirm",
        } for s in shifts]
        supabase.table("shift_logs").insert(log_rows).execute()
    except Exception:
        pass

    return {"message": f"已確認 {len(shifts)} 筆班別"}


@router.post("/schedule/unconfirm")
def unconfirm_shifts(
    shifts: List[ShiftUpdate],
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    uid = current_user.get("sub")
    role = current_user.get("role")
    if not shifts:
        return {"message": "已取消確認 0 筆"}

    now = datetime.utcnow().isoformat()
    shift_rows = [{
        "code": f"{s.nurse_uid}_{s.date}",
        "label": s.shift or "",
        "nurse_uid": s.nurse_uid,
        "date": s.date,
        "shift": s.shift,
        "confirmed": False,
        "updated_by": uid,
        "updated_at": now,
    } for s in shifts]
    supabase.table("shifts").upsert(shift_rows, on_conflict="code").execute()

    try:
        log_rows = [{
            "nurse_uid": s.nurse_uid, "date": s.date, "shift": s.shift,
            "changed_by": uid, "operator_uid": uid,
            "operator_role": role, "action": "unconfirm",
        } for s in shifts]
        supabase.table("shift_logs").insert(log_rows).execute()
    except Exception:
        pass
    return {"message": f"已取消確認 {len(shifts)} 筆"}


# ── 週期維護 Endpoints(清除類,不可還原)
def _cycle_range(cur_data: dict) -> tuple[str, str]:
    """取得目前預班週期 (start_date, end_date);未設定時拋 400。"""
    cycle = cur_data.get("cycle", {})
    start_str, end_str = cycle.get("start_date"), cycle.get("end_date")
    if not start_str or not end_str:
        raise HTTPException(400, "請先設定排班週期")
    return start_str, end_str


@router.post("/schedule/clear-unconfirmed")
def clear_unconfirmed_schedule(
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """清除此預班週期內未確認內容(含 CP-SAT 與人員未確認填寫),只保留已確認。"""
    rules_res = supabase.table("rules").select("id", "data").limit(1).execute()
    if not rules_res.data:
        raise HTTPException(400, "找不到規則資料")
    cur_data = rules_res.data[0].get("data") or {}
    rules_id = rules_res.data[0]["id"]

    start_str, end_str = _cycle_range(cur_data)

    rows_res = supabase.table("shifts").select("id") \
        .gte("date", start_str).lte("date", end_str).eq("confirmed", False).execute()
    ids = [r["id"] for r in (rows_res.data or [])]
    if ids:
        supabase.table("shifts").delete().in_("id", ids).execute()

    # CP-SAT 生成的都是未確認,清掉後把 last_generated_keys 也清掉
    cur_data["last_generated_keys"] = []
    supabase.table("rules").update({"data": cur_data}).eq("id", rules_id).execute()

    return {"message": f"✓ 已清除週期內未確認內容({len(ids)} 格)", "deleted": len(ids)}


@router.post("/schedule/clear-cycle")
def clear_cycle_schedule(
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """清除此預班週期內所有內容(含已確認、未確認、CP-SAT 生成)。"""
    rules_res = supabase.table("rules").select("id", "data").limit(1).execute()
    if not rules_res.data:
        raise HTTPException(400, "找不到規則資料")
    cur_data = rules_res.data[0].get("data") or {}
    rules_id = rules_res.data[0]["id"]

    start_str, end_str = _cycle_range(cur_data)

    rows_res = supabase.table("shifts").select("id") \
        .gte("date", start_str).lte("date", end_str).execute()
    ids = [r["id"] for r in (rows_res.data or [])]
    if ids:
        supabase.table("shifts").delete().in_("id", ids).execute()

    cur_data["last_generated_keys"] = []
    supabase.table("rules").update({"data": cur_data}).eq("id", rules_id).execute()

    return {"message": f"✓ 已清除週期內所有內容({len(ids)} 格)", "deleted": len(ids)}


@router.post("/schedule/clear-generated")
def clear_generated_schedule(
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """清除此預班週期 CP-SAT 生成內容(靠 last_generated_keys),只留下人員填寫內容(含已/未確認)。"""
    rules_res = supabase.table("rules").select("id", "data").limit(1).execute()
    if not rules_res.data:
        raise HTTPException(400, "找不到規則資料")
    cur_data = rules_res.data[0].get("data") or {}
    rules_id = rules_res.data[0]["id"]

    keys: list[str] = cur_data.get("last_generated_keys", [])
    if not keys:
        return {"message": "✓ 無需清除(沒有 CP-SAT 生成紀錄)", "deleted": 0}

    # 範圍一律以目前週期為準(生成後若週期改動,只動週期內的)
    start_str, end_str = _cycle_range(cur_data)

    key_set = set(keys)
    rows_res = supabase.table("shifts").select("id, nurse_uid, date") \
        .gte("date", start_str).lte("date", end_str).execute()
    ids_to_delete = [
        r["id"] for r in (rows_res.data or [])
        if f"{r['nurse_uid']}_{r['date']}" in key_set
    ]
    if ids_to_delete:
        supabase.table("shifts").delete().in_("id", ids_to_delete).execute()

    cur_data["last_generated_keys"] = []
    supabase.table("rules").update({"data": cur_data}).eq("id", rules_id).execute()

    return {"message": f"✓ 已清除 CP-SAT 生成內容({len(ids_to_delete)} 格)", "deleted": len(ids_to_delete)}


@router.post("/schedule/purge-old")
def purge_old_schedule(
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """清除往前 15 個月(450 天)以外所有班表(不可復原)。"""
    cutoff = (date_type.today() - timedelta(days=450)).isoformat()
    res = supabase.table("shifts").select("id").lt("date", cutoff).execute()
    ids = [r["id"] for r in (res.data or [])]
    if ids:
        supabase.table("shifts").delete().in_("id", ids).execute()
    return {"message": f"✓ 已清除 {cutoff} 之前的班表({len(ids)} 格)", "deleted": len(ids), "cutoff": cutoff}
