"""規則設定(GET/POST /rules)+ 公開登入/首頁設定(/login-config、/home-config)。"""
from datetime import datetime
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from auth import get_current_user, require_roles
from db import supabase

router = APIRouter()


# ── 操作紀錄輔助:top-level diff(前端送 /rules 時 payload top keys 即 scheduling/penalties/
# shift_restrictions/forbidden_pairs/shifts/extra_off_this_cycle/prev_cycle_counts 等,
# 對每個被動到的 key 寫一筆 log;penaltyForm 類 dict 另對 sub-key 再細 diff 填入 detail.sub_changes)
def _diff_top_level(before: dict, after: dict) -> list[dict]:
    changes: list[dict] = []
    all_keys = set((before or {}).keys()) | set((after or {}).keys())
    for k in sorted(all_keys):
        b = (before or {}).get(k)
        a = (after or {}).get(k)
        if b == a:
            continue
        entry: dict = {"key": k}
        # 若 before/after 皆 dict,再拆 sub_changes(e.g. penalties 下每個 penalty key)
        if isinstance(b, dict) and isinstance(a, dict):
            sub = []
            sub_keys = set(b.keys()) | set(a.keys())
            for sk in sorted(sub_keys):
                if b.get(sk) != a.get(sk):
                    sub.append({"key": sk, "before": b.get(sk), "after": a.get(sk)})
            entry["sub_changes"] = sub
        else:
            entry["before"] = b
            entry["after"] = a
        changes.append(entry)
    return changes


def _write_rule_log(operator_uid: str, operator_role: str, changes: list[dict]) -> None:
    """規則變更紀錄:寫一筆 shift_logs(action=rule_change,含 detail.changes)。

    Bug #7 修法:原本 nurse_uid=None 和 date=None 都撞 NOT NULL → insert 失敗 → try/except pass 吞掉
    → 所有懲罰值/排班規則調整的操作紀錄全漏。改成以 operator_uid 當 nurse_uid、今日當 date,
    並額外印 log 避免再被靜默吞。前端在 action==rule_change 時用 '系統' 顯示,不會露出此處欄位。
    """
    if not changes:
        return
    if not operator_uid:
        print("[RULE_LOG] 跳過:operator_uid 空,無法過 shift_logs.nurse_uid NOT NULL", flush=True)
        return
    _today = datetime.utcnow().date().isoformat()
    try:
        supabase.table("shift_logs").insert({
            # 以 operator_uid 當 nurse_uid 過 NOT NULL(前端 action==rule_change 時顯示「系統」而非此 uid)
            # 以今日當 date 過 NOT NULL(前端 action==rule_change 時不顯示 date 欄,或顯示「系統」)
            "nurse_uid": operator_uid,
            "date": _today,
            "changed_by": operator_uid,
            "operator_uid": operator_uid,
            "operator_role": operator_role,
            "action": "rule_change",
            "detail": {"changes": changes},
        }).execute()
    except Exception as e:
        print(f"[RULE_LOG] shift_logs insert 失敗:{e}", flush=True)


class RulesUpdate(BaseModel):
    rules: dict


# 護理師/dual 版 /rules 排除掉的大型管理用欄位(payload 可省 ~200KB)
# - login: 登入頁自訂背景圖 base64,僅登入頁用,護理師版用不到
# - schedule_backup / manual_backup: 管理員排班備份,護理師版用不到
# - modules: 首頁模組卡 (含 image base64),/home-config 已另外提供
NURSE_EXCLUDED_RULES_KEYS = frozenset({
    "login", "schedule_backup", "manual_backup", "modules",
})


@router.get("/rules")
def get_rules(current_user: dict = Depends(get_current_user)):
    # 只選 data 欄:省 id/key/value/updated_at/created_at 等用不到的欄位,縮小 payload
    res = supabase.table("rules").select("data").limit(1).execute()
    if not res.data:
        return {"rules": {}}
    data = res.data[0].get("data") or {}
    # 護理師/dual 不需要管理員大型資料,排除後 payload ~212KB → ~15KB,首次登入明顯加速
    role = current_user.get("role", "")
    if role in ("nurse", "dual"):
        data = {k: v for k, v in data.items() if k not in NURSE_EXCLUDED_RULES_KEYS}
    return {"rules": data}


class MyExtraOffUpdate(BaseModel):
    enabled: bool
    # 想多休幾天;0 = 從名單移除;1~3 = 強制多休 N 天(硬約束)。預設 1(向後相容舊呼叫)
    days: int = 1


@router.post("/my-extra-off")
def toggle_my_extra_off(
    body: MyExtraOffUpdate,
    current_user: dict = Depends(require_roles("nurse", "dual")),
):
    """護理師本人設定本期想多休的天數(當月限定)。

    權限:僅限 nurse/dual 自行設定。管理員 / 超管要幫護理師加入,
    請走管理員介面的「🎁 多餘 OFF 分配」區(POST /rules),以免此 endpoint
    把管理員 UID 誤寫入名單形成殘影。

    enabled 與 days 的語意:
      - enabled=False 或 days=0 → 從名單移除
      - enabled=True 且 days>=1 → 加入名單並設 days(1~3,>3 截斷為 3)
    """
    uid = current_user.get("sub") or current_user.get("uid")
    if not uid:
        return {"ok": False, "message": "缺少使用者 UID"}
    # 計算最終 days(0 = 移除)
    want_days = max(0, min(3, int(body.days or 0)))
    if not body.enabled:
        want_days = 0

    res = supabase.table("rules").select("id", "data").limit(1).execute()
    if not res.data:
        # 建一筆新的
        new_data = {"extra_off_this_cycle": [], "extra_off_days_by_uid": {}}
        if want_days > 0:
            new_data["extra_off_this_cycle"] = [uid]
            new_data["extra_off_days_by_uid"] = {uid: want_days}
        supabase.table("rules").insert({
            "key": "config",
            "value": "{}",
            "data": new_data,
        }).execute()
        return {"ok": True, "enabled": want_days > 0, "days": want_days}
    row = res.data[0]
    data = row.get("data") or {}
    if want_days > 0 and uid in (data.get("no_extra_off_this_cycle") or []):
        return {"ok": False, "message": "管理者已將你列入本期「多餘 OFF 不能多給」名單,無法申請多休"}
    cur_list = list(data.get("extra_off_this_cycle") or [])
    days_map = dict(data.get("extra_off_days_by_uid") or {})
    if want_days > 0:
        if uid not in cur_list:
            cur_list.append(uid)
        days_map[uid] = want_days
    else:
        cur_list = [x for x in cur_list if x != uid]
        days_map.pop(uid, None)
    data["extra_off_this_cycle"] = cur_list
    data["extra_off_days_by_uid"] = days_map
    supabase.table("rules").update({
        "data": data,
        "updated_at": datetime.utcnow().isoformat(),
    }).eq("id", row["id"]).execute()
    return {"ok": True, "enabled": want_days > 0, "days": want_days, "count": len(cur_list)}


@router.get("/login-config")
def get_login_config():
    """公開端點(登入頁未帶 token):回傳登入畫面自訂內容,未設定則回空值由前端用預設。"""
    res = supabase.table("rules").select("data").limit(1).execute()
    login = {}
    if res.data:
        login = (res.data[0].get("data") or {}).get("login") or {}
    return {
        "title": login.get("title") or "",
        "subtitle": login.get("subtitle") or "",
        "image": login.get("image") or "",
    }


# 登入後首頁的模組卡片預設值(大標/小標/圖片可於後台自訂;enabled 由程式控制)
DEFAULT_MODULES = [
    {"key": "schedule", "title": "排班系統", "tagline": "不來預班就沒得預班囉～", "enabled": True},
    {"key": "data",     "title": "學習系統", "tagline": "護理訓練小遊戲",           "enabled": True},
]


@router.get("/home-config")
def get_home_config(current_user: dict = Depends(get_current_user)):
    """登入後首頁的模組卡片設定:合併後台自訂與預設值。"""
    res = supabase.table("rules").select("data").limit(1).execute()
    saved: dict = {}
    if res.data:
        for m in ((res.data[0].get("data") or {}).get("modules") or []):
            if m.get("key"):
                saved[m["key"]] = m
    modules = []
    for d in DEFAULT_MODULES:
        s = saved.get(d["key"], {})
        modules.append({
            "key": d["key"],
            "title": s.get("title") or d["title"],
            "tagline": s.get("tagline") or d["tagline"],
            "image": s.get("image") or "",
            "enabled": d["enabled"],
        })
    return {"modules": modules}


@router.post("/rules")
def save_rules(
    body: RulesUpdate,
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    existing = supabase.table("rules").select("id", "data").limit(1).execute()
    final_data: dict = {}
    # 記下 before 用於 log diff
    _before_data: dict = {}
    if existing.data:
        current_data = existing.data[0].get("data") or {}
        _before_data = {k: current_data.get(k) for k in (body.rules or {}).keys()}  # 只對送出的 top keys 做 diff
        incoming = dict(body.rules)
        # modules 特殊處理:依 key 合併(更新有送的、保留沒送的),
        # 讓「排班後台」「學習系統後台」各自只送自己那張卡也不會蓋掉對方。
        if "modules" in incoming:
            cur = {m["key"]: m for m in (current_data.get("modules") or []) if m.get("key")}
            for m in incoming["modules"]:
                if m.get("key"):
                    cur[m["key"]] = m
            incoming["modules"] = list(cur.values())
        merged = {**current_data, **incoming}
        supabase.table("rules").update({
            "data": merged,
            "updated_at": datetime.utcnow().isoformat(),
        }).eq("id", existing.data[0]["id"]).execute()
        final_data = merged
    else:
        supabase.table("rules").insert({
            "key": "config",
            "value": "{}",
            "data": body.rules,
        }).execute()
        final_data = body.rules
    # 操作紀錄:對送出 payload 的 top-level keys 計算 before/after diff,寫一筆 log
    _after_sent = {k: final_data.get(k) for k in (body.rules or {}).keys()}
    _changes = _diff_top_level(_before_data, _after_sent)
    _write_rule_log(
        operator_uid=current_user.get("sub") or current_user.get("uid") or "",
        operator_role=current_user.get("role") or "",
        changes=_changes,
    )
    # 回傳儲存後實際的筆數,讓前端可以 verify 寫入成功
    return {
        "message": "規則已儲存",
        "saved_keys": list(dict(body.rules).keys()),
        "counts": {
            "shift_restrictions": len(final_data.get("shift_restrictions") or []),
            "forbidden_pairs": len(final_data.get("forbidden_pairs") or []),
            "forbidden_date_pairs": len(final_data.get("forbidden_date_pairs") or []),
        },
        "log_written": len(_changes),   # Bug #7 診斷:新 code 回傳有幾條 change 被寫入 log
    }
