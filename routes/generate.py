"""CP-SAT 排班生成 + 匯入 DB(/schedule/generate + /schedule/commit)。

這是整個系統最大最複雜的 module,含:
- CP-SAT 建模(H1-H20 + S1-S12)
- SA post-processing 掛入
- LOCAL-RESOLVE 局部改進
- Diag rescue 診斷救援
- H14 軟化 + C1 跨 attr 補償
- Warning 訊息組裝
- 匯入 shifts + 備份/清除既有資料
"""
import math, os
import threading, uuid, time as _gtime
from datetime import datetime, timedelta, date as date_type

from fastapi import APIRouter, Depends, HTTPException, Body
from ortools.sat.python import cp_model
from pydantic import BaseModel

from auth import get_current_user, require_roles
from db import supabase
from routes.shifts import ShiftUpdate

router = APIRouter()





def _explain_minimal_core(model, assume_reg, budget: float = 60.0) -> dict:
    """診斷模式:找出「最小衝突集合」= 拿掉其中任何一條就排得出來的條件組合。
    做法:全部條件開著求可行性 → 取求解器給的衝突核心 → 逐條試拿掉,拿掉後仍無解就丟掉(不是兇手)。"""
    import time as _time
    _t0 = _time.time()
    try:
        model.clear_objective()
    except AttributeError:
        model.minimize(0)
    try:
        model.clear_hints()
    except AttributeError:
        pass
    lits = [l for l, _ in assume_reg]
    label_of = {l.index: lbl for l, lbl in assume_reg}
    lit_of = {l.index: l for l in lits}

    def _solve(ass, tl):
        model.clear_assumptions()
        model.add_assumptions(ass)
        sv = cp_model.CpSolver()
        sv.parameters.max_time_in_seconds = max(0.5, tl)
        sv.parameters.num_workers = 8
        return sv.solve(model), sv

    st, sv = _solve(lits, min(30.0, budget))
    if st != cp_model.INFEASIBLE:
        print(f"[EXPLAIN] 全部條件求解 status={sv.status_name(st)},無法取得衝突集合")
        return {"explain": True, "status": sv.status_name(st), "core": [], "minimal": False}
    core = [lit_of[abs(i)] if abs(i) in lit_of else lit_of.get(i) for i in sv.sufficient_assumptions_for_infeasibility()]
    core = [c for c in core if c is not None]
    print(f"[EXPLAIN] 初始衝突核心 {len(core)} 條")
    minimal = True
    i = 0
    while i < len(core):
        remain = budget - (_time.time() - _t0)
        if remain <= 1:
            minimal = False
            break
        trial = core[:i] + core[i + 1:]
        st2, sv2 = _solve(trial, min(8.0, remain))
        if st2 == cp_model.INFEASIBLE:
            sub = set(abs(x) for x in sv2.sufficient_assumptions_for_infeasibility())
            core = [c for c in trial if c.index in sub] or trial
            i = min(i, len(core))
        else:
            if st2 != cp_model.FEASIBLE and st2 != cp_model.OPTIMAL:
                minimal = False   # 逾時:保守保留
            i += 1
    labels = []
    for c in core:
        lb = label_of.get(c.index)
        if lb and lb not in labels:
            labels.append(lb)
    print(f"[EXPLAIN] 最小衝突集合 {len(labels)} 條(minimal={minimal},{_time.time() - _t0:.1f}s):")
    for lb in labels:
        print(f"  ✗ {lb}")
    return {"explain": True, "status": "INFEASIBLE", "core": labels, "minimal": minimal}


def _format_explain_card(ex) -> str:
    """把最小衝突集合轉成給使用者看的白話說明。"""
    if not isinstance(ex, dict) or not ex.get("core"):
        return ""
    core = ex["core"]
    import re as _re
    # 找出條件裡提到的人名(預填/班別限制以人名開頭;規則以「— 人名」結尾)
    names = []
    for lb in core:
        m1 = _re.search(r"— (.+)$", lb)
        nm = m1.group(1).strip() if m1 else lb.split(" ")[0]
        if nm and nm not in names and not nm.startswith(("孤立日總數", "王不見王", "slack", "over", "應休優先")):
            names.append(nm)
    if len(names) == 1:
        head = f"❌ 排不出來:問題集中在「{names[0]}」,以下 {len(core)} 個條件無法同時成立"
    else:
        head = f"❌ 排不出來:以下 {len(core)} 個條件無法同時成立"
    lines = [head + ":"]
    for lb in core:
        if "預填" in lb or "已確認" in lb:
            tip = "← 可改這格預班"
        elif "班別限制" in lb:
            tip = "← 可調整班別限制的日期或班別"
        elif "王不見王" in lb:
            tip = "← 可調整王不見王設定"
        else:
            tip = "← 可在排班規則放寬"
        lines.append(f"  • {lb}  {tip}")
    lines.append("")
    lines.append("💡 改掉上面「任何一個」條件就能排出來。")
    if not ex.get("minimal", True):
        lines.append("(診斷時間有限,清單可能多列了幾條不相關的條件)")
    return "\n".join(lines)


class _ExplainModel(cp_model.CpModel):
    """診斷模式用:_ctx 不為 None 時,每條 add() 的約束都掛上 _ctx 開關(= 可被點名、可被拿掉的條件)"""
    def __init__(self):
        super().__init__()
        self._ctx = None

    def add(self, ct, *args, **kwargs):
        c = super().add(ct, *args, **kwargs)
        if self._ctx is not None:
            c.only_enforce_if(self._ctx)
        return c


# ── 生成工作(號碼牌)機制:背景執行緒算,前端輪詢;一次只算一個,避免互搶 CPU ──
_JOBS: dict = {}
_JOB_RUN_LOCK = threading.Lock()
_JOB_TLS = threading.local()


def _job_register(_s):
    """把目前在算的 solver 登記到工作上,取消時可以叫停"""
    _j = getattr(_JOB_TLS, "job", None)
    if _j is not None:
        _j["solver"] = _s
        if _j.get("cancel"):
            try: _s.stop_search()
            except Exception: pass


def _job_check_cancel():
    _j = getattr(_JOB_TLS, "job", None)
    if _j is not None and _j.get("cancel"):
        raise HTTPException(status_code=499, detail="已取消生成")


def _cpu_info() -> str:
    _q = ""
    try:
        with open("/sys/fs/cgroup/cpu.max") as _f:
            _a, _b = _f.read().split()[:2]
            if _a != "max":
                _q = f" 配額≈{int(_a) / int(_b):.1f} 核"
    except Exception:
        pass
    return f"os.cpu_count={os.cpu_count()}{_q}"


@router.post("/schedule/generate")
def generate_schedule(
    overwrite_confirmed: bool = False,
    profile: str = "balanced",   # smooth=順班優先 / fair=公平優先 / balanced=預設
    seed: int = 0,                # 前端指定 seed(0=用預設);balanced 會自動 fallback 到下一個 seed
    random_search: int = 0,       # 1=啟用 CP-SAT 隨機探索(randomize_search),適合 seed 都卡住時
    debug_skip: str = "",         # 除錯:逗號分隔要跳過的硬規則(優先於環境變數 DEBUG_SKIP_RULES)
    skip_locks_for: str = "",     # 除錯:逗號分隔 uid,跳過這些護理師的預填(用於 bisection 找兇手)
    skip_cells: str = "",         # 除錯:逗號分隔 uid:date,跳過這些特定格(用於細粒度 bisection)
    two_phase: int = 0,           # 1=兩階段求解(Phase1 找可行解 → Phase2 暖啟動優化),適合硬約束多卡 UNKNOWN 場景
    multi_seed: int = 0,          # 1=多種子並跑:兩個 seed 同時解(CPU 對半),留 objective 較低者
    precheck: int = 0,            # 內部用:1=只跑預先檢查(健檢用),回傳 {critical, warning}
    explain: int = 0,             # 內部用:1=診斷模式(排不出來時自動呼叫),把預填/限制/各規則都變成可點名條件,回傳最小衝突集合
    solve_budget: float = 0,      # 求解時間預算(秒):0=同步請求預設 GEN_SOLVE_BUDGET;<0=背景工作預設 GEN_JOB_SOLVE_BUDGET
    body: dict = Body(default={}),   # 可選 body:{"hint_schedules": {uid: {date: shift}}} 供暖啟動
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """
    CP-SAT 排班演算法，遵守以下規則：
    硬規則：leader 配置、反向班、每週至少休1天、每週至多兩種班別、連班上限
    軟規則：順班（同種班連排）、固定班不切換、符合各班人數需求
    休假規則：週期首週末不同時休、每週休假上限、一例一休、特休最高順位
    """
    operator_uid = current_user.get("sub")

    # 內建原則：已填班別（含未確認）一律保留，只填寫空白格子
    overwrite_confirmed = False

    # 除錯用：DEBUG_SKIP_RULES=rule4,one17,... 可停用特定硬規則群組（生產環境不設定即無作用）
    # query param debug_skip 優先(方便逐個試)
    _skip_src = debug_skip or os.getenv("DEBUG_SKIP_RULES", "")
    DEBUG_SKIP = set(filter(None, _skip_src.split(",")))
    SKIP_LOCKS_UIDS = set(filter(None, (skip_locks_for or "").split(",")))
    SKIP_CELLS = set()  # set of (uid, date_str) tuples
    for _item in filter(None, (skip_cells or "").split(",")):
        if ":" in _item:
            _u, _d = _item.split(":", 1)
            SKIP_CELLS.add((_u.strip(), _d.strip()))
    if SKIP_LOCKS_UIDS:
        print(f"[SKIP_LOCKS_FOR] 跳過預填:{sorted(SKIP_LOCKS_UIDS)}", flush=True)
    if SKIP_CELLS:
        print(f"[SKIP_CELLS] 跳過特定格:{sorted(SKIP_CELLS)}", flush=True)
    if DEBUG_SKIP:
        print(f"[DEBUG_SKIP] 已跳過硬規則:{sorted(DEBUG_SKIP)}")

    # ── 讀取規則
    rules_res = supabase.table("rules").select("*").limit(1).execute()
    if not rules_res.data:
        raise HTTPException(400, "請先設定排班規則")
    rules = rules_res.data[0].get("data") or {}

    # ── 懲罰值讀取優先序：rules.penalties (後台 UI) > env (Railway) > hardcoded default
    _pen_cfg: dict = rules.get("penalties") or {}
    def pen(key: str, default: int) -> int:
        v = _pen_cfg.get(key)
        if v is None:
            v = os.getenv(key)
        try:
            return int(v) if v is not None and str(v).strip() != "" else default
        except (ValueError, TypeError):
            return default
    def pen_float(key: str, default: float) -> float:
        v = _pen_cfg.get(key)
        if v is None:
            v = os.getenv(key)
        try:
            return float(v) if v is not None and str(v).strip() != "" else default
        except (ValueError, TypeError):
            return default

    # 權重版本：smooth=順班優先（切換懲罰×倍率）；fair=公平優先（比例/公平懲罰×倍率）
    SWITCH_MULT = pen_float("SMOOTH_SWITCH_MULT", 2.0) if profile == "smooth" else 1.0
    FAIR_MULT   = pen_float("FAIR_DIST_MULT",   2.0) if profile == "fair"   else 1.0

    cycle      = rules.get("cycle", {})
    scheduling = rules.get("scheduling", {})
    ratio      = rules.get("ratio", {})
    ratio_overrides_list = rules.get("ratio_overrides", [])
    ratio_overrides = {o["nurse_uid"]: o["ratio"] for o in ratio_overrides_list}
    # 班別限制(特殊情況):某護理師在某段日期若排上班只能是指定班別(例:莉莉 12/14-1/3 只能 D,帶新人)
    # 格式:[{nurse_uid, start_date, end_date, allowed_shifts:["D"]}]
    # 作用:對 (m, t) 的 WORK si 加硬約束,OFF 不受限
    _shift_restrictions_list = rules.get("shift_restrictions", []) or []
    # 王不見王(禁止配對):兩位護理師不能同一天同一班
    # 格式:[{a_uid, b_uid, start_date?, end_date?}]
    #   固定行為:這兩人不可以排到同一班種(D/E/N),不同班可以
    #   start_date/end_date 可省略 → 整個週期生效
    # 優化 #15:移除 same_day 模式(前端 UI 已只用 same_shift),簡化邏輯
    _forbidden_pairs_list = rules.get("forbidden_pairs", []) or []
    # 多餘 OFF 優先分配(當月限定):本期想多放假的護理師 UID 清單
    # 格式:["uid1", "uid2", ...]
    # 作用:這些人的 OVER_OFF_PENALTY 大幅下調 → solver 優先把多餘 OFF 分給他們
    _extra_off_uids: set = set(rules.get("extra_off_this_cycle") or [])
    # per-uid 想多休天數(問卷填的 N,範圍 1~3);沒條目的人預設走 EXTRA_OFF_MIN_DAYS
    _extra_off_days_by_uid: dict = dict(rules.get("extra_off_days_by_uid") or {})
    # 「多餘 OFF 絕對不能多給」名單(本期限定,管理者填):OFF 不超過應休、不排額外特休 V(硬規則)
    # 與「多餘 OFF 分配」名單衝突時以「不能多給」為準
    _no_extra_off_uids: set = set(rules.get("no_extra_off_this_cycle") or [])
    # 「某天不要某班」(管理員填,硬規則):{uid: {date: ["OFF","D","E","N"]}}
    # 只對空白格生效(已有預班/匯入的班以預班為準);不要 OFF = 當天要上班(也不排特休 V)
    _avoid_map: dict = {}
    for _au, _dm in (rules.get("avoid_shifts") or {}).items():
        if isinstance(_dm, dict):
            _avoid_map[_au] = {d: [c for c in (v or []) if c in ("OFF", "D", "E", "N")] for d, v in _dm.items()}
    _extra_off_uids -= _no_extra_off_uids
    # 診斷訊息:班別限制 / 王不見王 的套用情況,放進生成結果 warnings 讓使用者可見
    _extra_rules_diag: list[str] = []

    start_str = cycle.get("start_date")
    end_str   = cycle.get("end_date")
    if not start_str or not end_str:
        raise HTTPException(400, "請先在「排班週期」設定開始與結束日期")

    start_d = date_type.fromisoformat(start_str)
    end_d   = date_type.fromisoformat(end_str)
    cycle_dates = [
        (start_d + timedelta(days=i)).isoformat()
        for i in range((end_d - start_d).days + 1)
    ]
    n = len(cycle_dates)
    weekdays = [(start_d + timedelta(days=i)).weekday() for i in range(n)]
    # weekday(): Mon=0 … Sat=5, Sun=6

    # ── 規則參數
    max_consec   = int(scheduling.get("max_consecutive_work", 5))
    daily_d      = int(scheduling.get("daily_d", 3))
    daily_e      = int(scheduling.get("daily_e", 3))
    daily_n      = int(scheduling.get("daily_n", 3))
    # 特殊日期人數覆蓋：{date_str: {D:int, E:int, N:int}}
    _special_raw = scheduling.get("special_dates", [])
    special_dates_map: dict[str, dict[str, int]] = {
        sd["date"]: {"D": int(sd.get("d", daily_d)), "E": int(sd.get("e", daily_e)), "N": int(sd.get("n", daily_n))}
        for sd in (_special_raw or []) if sd.get("date")
    }
    # 每日實際需求人數（考慮特殊日期覆蓋）
    day_d = [special_dates_map.get(cycle_dates[t], {}).get("D", daily_d) for t in range(n)]
    day_e = [special_dates_map.get(cycle_dates[t], {}).get("E", daily_e) for t in range(n)]
    day_n = [special_dates_map.get(cycle_dates[t], {}).get("N", daily_n) for t in range(n)]
    total_work_demand = sum(day_d[t] + day_e[t] + day_n[t] for t in range(n))
    no_reverse   = True   # 反向班禁止：固定硬規則，不可關閉（忽略舊設定值）
    restrict_first_weekend = bool(scheduling.get("restrict_first_weekend", True))
    one_in_seven = bool(scheduling.get("one_in_seven", True))   # 一例一休
    # H22 不足 8 天休時盡量一例一休:actual_off < 8 時強制每週 OFF ≤ 2,把 shortfall 集中到少數週
    # 避免 [1,3,2,1] 類散亂 pattern;應休 ≥ 8 的人不受限(包含多餘 OFF 名單)
    concentrate_shortfall = bool(scheduling.get("concentrate_shortfall", True))
    lock_first_day       = bool(scheduling.get("lock_first_day", True))
    weekly_max_off_auto  = int(scheduling.get("weekly_max_off_auto", 3))   # 自動休連續天數上限
    weekly_max_off_total = int(scheduling.get("weekly_max_off_total", 3))  # 每週應休總上限
    holiday_days = int(cycle.get("holiday_days", 0))
    full_off  = min(8 + holiday_days, 13)
    # 半職可上天數（小數點無條件捨去）→ 應休 = 28 - 可上天數
    part_work = math.floor((160 - holiday_days * 8) / 2 / 8)
    part_off  = 28 - part_work

    # 從規則讀取班別定義（前端班別設定儲存的三分類）
    shift_defs = rules.get("shifts", {})
    _rest_defs  = shift_defs.get("rest", [])   # 應休班別（OFF、半）
    _leave_defs = shift_defs.get("off",  [])   # 放假/調整類（V、喪、員⋯）
    _work_defs  = shift_defs.get("work", [])   # 上班類（D、E、N、會、公、書記⋯）

    # 應休代碼集：計入應休天數名額（預設 OFF + 半）
    REST_CODES = {s["code"] for s in _rest_defs if s.get("code")} or {"OFF", "半"}
    # 放假/調整代碼集：最高順位鎖定，不佔應休名額（預設 V、員⋯）
    LEAVE_ADJUST = {s["code"] for s in _leave_defs if s.get("code")} or {"V", "員", "喪", "延休", "補休", "調移"}
    # 行政類上班班別：視同 D（套用 D 的所有規則：反向班、連續上班等），但不佔臨床人力名額
    # （S1/S11/S12 排除）。凡標 admin_only、或非 D/E/N 的上班類（如 會/公/書）皆納入。
    ADMIN_SHIFTS = {
        s["code"] for s in _work_defs
        if s.get("code") and (s.get("admin_only") or s["code"] not in ("D", "E", "N"))
    } or {"會", "公", "書記"}
    # 固定班型索引（用於軟懲罰）
    FIXED_SHIFT_MAP = {"固定D": 0, "固定E": 1, "固定N": 2}

    # ── 讀取護理師（排除行政人員：可預班但不參與生成）
    try:
        nurses_res = supabase.table("users").select(
            "uid, name, attr, halftime, level, admin_staff, is_trainee, mentor_uid, terminated_at, level_effective_from"
        ).in_("role", ["nurse", "dual"]).order("sort_order").execute()
    except Exception:
        # 老 schema 沒有 terminated_at
        nurses_res = supabase.table("users").select(
            "uid, name, attr, halftime, level, admin_staff, is_trainee, mentor_uid"
        ).in_("role", ["nurse", "dual"]).order("sort_order").execute()
    nurses = [n for n in (nurses_res.data or []) if not n.get("admin_staff")]
    # 過濾:離職日在週期開始前 → 完全不列入 solver
    nurses = [
        n for n in nurses
        if not n.get("terminated_at")
        or date_type.fromisoformat(n["terminated_at"]) >= start_d
    ]
    if not nurses:
        raise HTTPException(400, "尚無護理師帳號")

    # ── 計算每位離職者在本週期的 eff_days + min_OFF/max_OFF
    # dep_info[uid] = {eff_days, full_weeks, partial_days, min_off, max_off, term_date_idx}
    # 離職者的 OFF 配額 = 一例一休基本 + 在職期間遇到的國定假日天數
    # 國定假日日期清單 cycle.holiday_dates(YYYY-MM-DD 陣列),僅對離職者生效
    _holiday_date_set: set[date_type] = set()
    for _hd in (cycle.get("holiday_dates") or []):
        try:
            _holiday_date_set.add(date_type.fromisoformat(str(_hd)))
        except (ValueError, TypeError):
            pass
    dep_info: dict[str, dict] = {}
    # [DIAG] 列出所有 nurse 的 terminated_at 原始值,方便 debug「不該離職卻被當離職」
    for _nu in nurses:
        print(f"[DIAG-TERM] uid={_nu.get('uid')} name={_nu.get('name')} terminated_at={_nu.get('terminated_at')!r}")
    for _nu in nurses:
        _t_str = _nu.get("terminated_at")
        if not _t_str:
            continue
        try:
            _t_date = date_type.fromisoformat(_t_str)
        except (ValueError, TypeError):
            continue
        if _t_date >= end_d:
            continue  # 整個週期都在職,不算離職者
        _eff = (_t_date - start_d).days + 1
        if _eff <= 0:
            continue
        print(f"[DIAG-TERM] → DEP_INFO ADD uid={_nu.get('uid')} name={_nu.get('name')} term={_t_str} eff={_eff}")
        _full = _eff // 7
        _partial = _eff % 7
        # 在職期間的國定假日天數(start_d <= h <= _t_date)
        _holiday_in_service = sum(1 for h in _holiday_date_set if start_d <= h <= _t_date)
        # 基本配額 = 一例一休 2 倍 + partial 6 時強制 +1(短週 OFF 下限)
        _base_off = _full * 2 + (1 if _partial == 6 else 0)
        # 總配額區間:
        #   下限 = base(一例一休) + holidays (holiday 是 entitlement,必拿)
        #   上限 = base + partial 彈性 + holidays (容納 partial 填滿 + 全數假日)
        # 分佈控制由「每週硬上限 2+bonus_wi, sum(bonus)=holidays」另外加約束
        _partial_slack = 2 if (_partial > 0 and _partial != 6) else (1 if _partial == 6 else 0)
        dep_info[_nu["uid"]] = {
            "eff_days": _eff,
            "full_weeks": _full,
            "partial_days": _partial,
            "min_off": _base_off + _holiday_in_service,
            "max_off": _base_off + _partial_slack + _holiday_in_service,
            "holiday_in_service": _holiday_in_service,
            "term_date_idx": _eff - 1,   # 最後上班日的 t index
        }
    M = len(nurses)
    nid = {n["uid"]: i for i, n in enumerate(nurses)}
    # 新人：照排班規則排、但不計臨床人數（S1/S11/S12 排除）；有導師則軟性跟隨其班
    trainee_set = {i for i, nu in enumerate(nurses) if nu.get("is_trainee")}
    mentor_of = {}   # 新人 index → 導師 index（導師須為名單內、非新人）
    for i, nu in enumerate(nurses):
        if nu.get("is_trainee") and nu.get("mentor_uid"):
            mj = nid.get(nu["mentor_uid"])
            if mj is not None and mj not in trainee_set and mj != i:
                mentor_of[i] = mj
    MENTOR_FOLLOW_PENALTY = pen("MENTOR_FOLLOW_PENALTY", 5000)  # 新人每天與導師不同班的軟懲罰

    # ── 讀取已確認班 / 指定班（含特休、指定休）
    existing_res = supabase.table("shifts").select("nurse_uid, date, shift, confirmed") \
        .gte("date", start_str).lte("date", end_str).execute()
    existing: dict[tuple, dict] = {
        (r["nurse_uid"], r["date"]): r
        for r in (existing_res.data or [])
    }

    # ── helper：計算各護理師每週的 ISO 週邊界
    def week_ranges(dates: list[str]) -> list[tuple[int,int]]:
        """回傳 [(start_i, end_i)] 代表週一到週日的日期索引範圍（週期內）"""
        weeks = []
        i = 0
        while i < len(dates):
            wd = weekdays[i]
            week_start = i - wd  # Mon of that week (may be < 0)
            week_end   = week_start + 6
            # 夾到週期內
            ws = max(0, week_start)
            we = min(len(dates) - 1, week_end)
            weeks.append((ws, we))
            # 跳到下個週一
            i = week_end + 1
        return weeks
    weeks = week_ranges(cycle_dates)

    # ── 計算各護理師應排班次數（依比例）
    def shift_counts(attr: str, work_days: int, nurse_uid: str) -> tuple[int,int,int]:
        if attr == "固定D": return (work_days, 0, 0)
        if attr == "固定E": return (0, work_days, 0)
        if attr == "固定N": return (0, 0, work_days)
        ov = ratio_overrides.get(nurse_uid, {})
        def r(key, default=1): return max(1, int(ov.get(key, ratio.get(key, default))))
        if attr == "輪班DE":
            rd, re = r("D",1), r("E",1); tot = rd+re
            d = round(work_days*rd/tot); return (d, work_days-d, 0)
        if attr == "輪班EN":
            re, rn = r("E",1), r("N",1); tot = re+rn
            e = round(work_days*re/tot); return (0, e, work_days-e)
        if attr == "輪班DN":
            rd, rn = r("D",1), r("N",1); tot = rd+rn
            d = round(work_days*rd/tot); return (d, 0, work_days-d)
        rd, re, rn = r("D",1), r("E",1), r("N",1); tot = rd+re+rn
        d = round(work_days*rd/tot); e = round(work_days*re/tot)
        return (d, e, work_days-d-e)

    # ── 允許班種（依輪班屬性）
    SHIFT_ALLOWED: dict[str, list[str]] = {
        "固定D":   ["D"],
        "固定E":   ["E"],
        "固定N":   ["N"],
        "輪班DE":  ["D","E"],
        "輪班EN":  ["E","N"],
        "輪班DN":  ["D","N"],
        "輪班DEN": ["D","E","N"],
    }
    WORK_SHIFTS = ["D","E","N"]
    SI = {s: i for i, s in enumerate(["D","E","N","OFF"])}  # shift index

    # ── 統一時間軸：history（固定值，不建決策變數）+ decision（待排班，t=0..n-1）
    # HISTORY_DAYS 依規則動態決定，涵蓋所有需要跨界回看的限制（連續上班、反向班 2 日間隔等），
    # 不硬編碼固定天數，之後更換排班區間或規則參數會自動調整。
    HISTORY_DAYS = max(max_consec, weekly_max_off_total, weekly_max_off_auto, 2)
    hist_dates_list = [(start_d - timedelta(days=HISTORY_DAYS - i)).isoformat() for i in range(HISTORY_DAYS)]
    hist_res = supabase.table("shifts").select("nurse_uid, date, shift") \
        .gte("date", hist_dates_list[0]).lte("date", hist_dates_list[-1]).execute()
    hist_raw_by_nurse: dict[str, list[str]] = {}
    for r in (hist_res.data or []):
        uid_r = r["nurse_uid"]
        if uid_r not in hist_raw_by_nurse:
            hist_raw_by_nurse[uid_r] = ["OFF"] * HISTORY_DAYS
        try:
            idx = hist_dates_list.index(r["date"])
            hist_raw_by_nurse[uid_r][idx] = r.get("shift") or "OFF"
        except ValueError:
            pass

    def _hist_shift_to_si(raw: str) -> int:
        """歷史班別代碼 → shift index（0=D,1=E,2=N,3=OFF-equivalent）。
        行政班視同 D；應休/放假調整/OFF 一律視為 OFF-equivalent（不算連續上班）。"""
        s = raw or "OFF"
        if s in ADMIN_SHIFTS:
            return 0
        if s in REST_CODES or s in LEAVE_ADJUST or s == "OFF":
            return 3
        return SI.get(s, 3)

    # hist_si[m] = 固定的歷史 shift index 序列，長度 HISTORY_DAYS（最舊在前，最新在後即 day -1）
    hist_si: dict[int, list[int]] = {}

    # ── CP-SAT 模型
    model = _ExplainModel() if explain else cp_model.CpModel()

    # ── 診斷模式:把一段約束包成「可點名的條件」(一個 assumption 開關);一般模式不做事
    _grp_stack: list = []
    def _grp_begin(label: str):
        if not explain:
            return
        _lit = model.new_bool_var(f"grp_{len(assume_reg)}")
        assume_reg.append((_lit, label))
        _grp_stack.append(model._ctx)
        model._ctx = _lit
    def _grp_end():
        if not explain or not _grp_stack:
            return
        model._ctx = _grp_stack.pop()
    leave_adjust_per_m: dict[int, set[int]] = {}  # 各護理師的 LEAVE_ADJUST 天索引
    locked_si_counts_per_m: dict[int, list[int]] = {}  # 各護理師已鎖定工作班數量 [D,E,N]（供比例硬上限讓路）
    off_slack_vars: list[tuple[int, any]] = []     # (m, slack_var, pen) for shortage warning
    over_off_vars: list = []                        # (m, over_off_var) for H18 應休優先

    # x[m][t] ∈ {0,1,2,3} → D/E/N/OFF
    x: list[list] = [
        [model.new_int_var(0, 3, f"x_{m}_{t}") for t in range(n)]
        for m in range(M)
    ]
    # bool 變數：is_shift[m][t][s]
    b: list[list[list]] = [
        [[model.new_bool_var(f"b_{m}_{t}_{s}") for s in range(4)] for t in range(n)]
        for m in range(M)
    ]

    def bx(m: int, t: int, s: int):
        """統一時間軸存取：t<0 → 歷史固定值（0/1 常數）；t>=0 → 決策變數 b[m][t][s]。"""
        if t < 0:
            return 1 if hist_si[m][t + HISTORY_DAYS] == s else 0
        return b[m][t][s]

    penalties: list = []
    prefill_conflicts: list[str] = []  # 預填班別與輪班屬性不符的清單
    # 可放寬硬規則的 assumption 開關（正常求解全設為真；無解時用來找 infeasible core）
    assume_reg: list[tuple[object, str]] = []  # (BoolVar, 人類可讀標籤)
    # Bug 3 三次修正:保存 ★ 名單人的 (free_off vars, off_days 目標),供「實際多拿 N 天 OFF」硬約束使用
    _extra_off_data_by_m: dict[int, tuple[list, int]] = {}  # m_i → (free_off list, off_days)
    # 額外特休(2026-12-18 用戶規則):OFF 只到基本配額,超過的休假一律算特休 V。
    # ev_vars[(m,t)] = 1 → 該格是休假但標成「額外 V」(不算 OFF、不能湊一例一休、不受離職者每週 OFF 上限)
    ev_vars: dict[tuple[int, int], object] = {}
    EXTRA_V_CODE = "V"
    # 行政班格 (m, t)：這些格視同 D 套用 D 規則，但不佔臨床人力（S1/S11/S12 排除）
    admin_cells: set[tuple[int, int]] = set()
    # 優化 #11:預填已鎖格的 (m, t) → si 查詢(0=D, 1=E, 2=N, 3=OFF),供 mentor_diff 常數化
    locked_shift_idx: dict[int, dict[int, int]] = {}
    for m in range(M):
        nurse = nurses[m]
        attr  = nurse.get("attr") or "輪班DEN"
        is_ht = nurse.get("halftime", False)
        lvl   = nurse.get("level", "member")
        uid   = nurse["uid"]

        hist_si[m] = [
            _hist_shift_to_si(s) for s in hist_raw_by_nurse.get(uid, ["OFF"] * HISTORY_DAYS)
        ]

        # x ↔ b 對應
        for t in range(n):
            model.add(x[m][t] == sum(s * b[m][t][s] for s in range(4)))
            model.add_exactly_one(b[m][t])

        # ── 鎖定預填班 / 放假調整類
        locked_off_days_m: set[int] = set()    # 指定 OFF（計入應休名額）
        leave_adjust_days_m: set[int] = set()  # 放假/調整類（不佔應休名額）
        exception_days_m: dict[int, int] = {}   # 屬性衝突的預填格 t→si（跳過允許班種限制）
        nurse_name = nurse.get("name") or uid

        # ── 離職者:鎖定 t >= eff_days 為 OFF,並標記為 terminated_days_m
        # terminated_days_m 跟 leave_adjust_days_m 類似:不計入應休配額、不佔週 OFF 上限
        terminated_days_m: set[int] = set()
        _dep = dep_info.get(uid)
        if _dep:
            _eff = _dep["eff_days"]
            for _t in range(_eff, n):
                model.add(b[m][_t][3] == 1)   # 鎖 OFF
                terminated_days_m.add(_t)
                locked_shift_idx.setdefault(m, {})[_t] = 3   # 優化 #11:供 mentor_diff 常數化
            # partial = 6 強制 1 OFF(例假不可省):在 partial 6 天內至少 1 OFF
            if _dep["partial_days"] == 6:
                _partial_start = _dep["full_weeks"] * 7
                _partial_days = list(range(_partial_start, _eff))   # eff_days 不含,所以 [start, eff)
                if _partial_days:
                    model.add(sum(b[m][_t][3] for _t in _partial_days) >= 1)
            # 離職者最後上班日(= terminated_at 當天):硬規則禁 E、禁 N
            # 只能排 D / OFF / 應休班別(V/公/喪/員) / 調整類班別(LEAVE_ADJUST)
            # 配套:離職者孤立日上限已放寬到與一般相同(見 ISO_MAX_PER_NURSE),避免夾擊 INFEASIBLE
            # DEBUG_SKIP_RULES=term_last_day 可關閉此條(用於診斷)
            _t_last = _dep["term_date_idx"]
            if 0 <= _t_last < n and "term_last_day" not in DEBUG_SKIP:
                # b[m][t][1]=E, b[m][t][2]=N → 兩者皆 0
                _a_tld = model.new_bool_var(f"a_tld_{m}")
                model.add(b[m][_t_last][1] + b[m][_t_last][2] == 0).only_enforce_if(_a_tld)
                assume_reg.append((_a_tld, f"離職者最後上班日禁 E/N — {nurse_name}"))

        for t, d_str in enumerate(cycle_dates):
            key = (uid, d_str)
            if "locks" in DEBUG_SKIP or uid in SKIP_LOCKS_UIDS or (uid, d_str) in SKIP_CELLS or key not in existing:
                continue
            # 離職者:離職日之後的天數一律忽略預填(即使 DB 殘留,也被 terminated_days_m 鎖 OFF 覆蓋)
            if t in terminated_days_m:
                continue
            row = existing[key]
            # shift 為空（被清除的殘留列）→ 視為空白格，不鎖定
            if not row.get("shift"):
                continue
            orig_shift = row["shift"]
            confirmed = row.get("confirmed", False)
            _grp_end()
            _grp_begin(f"{nurse_name} {int(d_str[5:7])}/{int(d_str[8:10])} {'已確認' if confirmed else '預填'} {orig_shift}")

            # 已確認班 + overwrite_confirmed → 跳過（讓 CP-SAT 重排）
            if confirmed and overwrite_confirmed:
                continue

            shift = orig_shift

            # 行政班（書/會/公）：視同 D，套用 D 的所有規則（反向班、連續上班、每週兩種班等），
            # 且算「上班」（計入連續上班、不算應休）。但不佔臨床人力名額 → 記入 admin_cells，
            # 由下方 S1/S11/S12 排除。求解後由還原邏輯改回原行政碼顯示。
            # 不 continue：往下走工作班鎖定（x=D）與固定/允許班種的例外處理。
            if shift in ADMIN_SHIFTS:
                shift = "D"
                admin_cells.add((m, t))

            # 放假/調整類：鎖定為 OFF，不佔應休名額（最高優先）
            if shift in LEAVE_ADJUST:
                model.add(x[m][t] == 3)
                leave_adjust_days_m.add(t)
                locked_shift_idx.setdefault(m, {})[t] = 3
                continue

            # 應休類（半等）：鎖定為 OFF，計入應休名額
            if shift in REST_CODES and shift != "OFF":
                model.add(x[m][t] == 3)
                locked_off_days_m.add(t)
                locked_shift_idx.setdefault(m, {})[t] = 3
                continue

            # OFF：鎖定
            if shift == "OFF":
                model.add(x[m][t] == 3)
                locked_off_days_m.add(t)
                locked_shift_idx.setdefault(m, {})[t] = 3
                continue

            # 工作班（D/E/N 等）：所有預填一律鎖定
            si = SI.get(shift)
            if si is not None:
                model.add(x[m][t] == si)
                locked_si_counts_per_m.setdefault(m, [0, 0, 0])[si] += 1
                locked_shift_idx.setdefault(m, {})[t] = si
                # 檢查是否與輪班屬性衝突（輪班類與固定班都追蹤例外日）
                fixed_si_check = FIXED_SHIFT_MAP.get(attr)
                _pf_verb = "已確認" if confirmed else "預填"
                if fixed_si_check is not None:
                    if si != fixed_si_check:
                        exception_days_m[t] = si
                        prefill_conflicts.append(
                            f"【班種衝突】{nurse_name}（{attr}）{d_str} {_pf_verb} {orig_shift} 班"
                        )
                else:
                    allowed_check = SHIFT_ALLOWED.get(attr, WORK_SHIFTS)
                    if shift not in allowed_check:
                        exception_days_m[t] = si
                        prefill_conflicts.append(
                            f"【班種衝突】{nurse_name}（{attr}）{d_str} {_pf_verb} {orig_shift} 班"
                        )

        _grp_end()   # 結束最後一格預填的條件
        # ── 允許班種限制（輪班類硬限制；固定班改用軟懲罰；例外日跳過）
        # 自由格仍嚴格維持原班屬允許班種（不含例外班種）。例外日鎖定造成的第三種班種
        # 疊加「硬規則4：每週至多兩種班別」（絕對值，見下方）後，會自然逼迫求解器
        # 讓該週自由格只保留原兩種班別中的其中一種（例如輪班DE遇例外N → 自由格收斂為全D或全E）
        fixed_si = FIXED_SHIFT_MAP.get(attr)
        if fixed_si is None:
            allowed = SHIFT_ALLOWED.get(attr, WORK_SHIFTS)
            allowed_si = set(SI[s] for s in allowed) | {3}
            _grp_begin(f"輪班屬性 {attr} 只能上 {'/'.join(SHIFT_ALLOWED.get(attr, WORK_SHIFTS))} — {nurse_name}")
            if "allowed" not in DEBUG_SKIP:
                # 嚴格禁止非 attr 班別
                for t in range(n):
                    if t in exception_days_m:
                        continue  # 屬性衝突的預填日:保留預填值,跳過班種限制
                    for s in range(4):
                        if s not in allowed_si:
                            model.add(b[m][t][s] == 0)

        # ── 休假天數（LEAVE_ADJUST 不計入應休名額）
            _grp_end()
        la_count = len(leave_adjust_days_m)
        # 離職者:採用對照表動態 quota(eff_days → min_off/max_off),SLACK=0 不允許少於 min_off
        if _dep:
            off_days = _dep["min_off"]        # 下限(硬規則來自 1 例 1 休 + partial 6)
            off_upper = _dep["min_off"]       # OFF 上限 = 基本配額(含國定假日);超過的休假改排額外 V
            _slack_max = 0                    # 離職者不允許 slack
        else:
            guaranteed_off = part_off if is_ht else full_off
            off_days = guaranteed_off  # 全職用 full_off，半職用 part_off
            off_days = max(0, min(off_days, n - la_count - 1))
            off_upper = off_days
            _slack_max = max(0, pen("SLACK_MAX_PER_NURSE", 0))   # 每人少休上限(人力吃緊時可拉高至 5-7)

        # 應休 OFF（排除 LEAVE_ADJUST + 離職者的鎖定 OFF）
        free_off = [b[m][t][3] for t in range(n) if t not in leave_adjust_days_m and t not in terminated_days_m]
        # ── 額外特休 V:只有「沒預填」的休假格可以變成額外 V;預填的 OFF 維持 OFF
        _ev_m: dict[int, object] = {}
        _prefilled_off_cnt = 0
        for t in range(n):
            if t in leave_adjust_days_m or t in terminated_days_m:
                continue
            _row_ev = existing.get((uid, cycle_dates[t]))
            if _row_ev and _row_ev.get("shift"):
                if b[m][t][3] is not None and (_row_ev.get("shift") in REST_CODES or _row_ev.get("shift") == "OFF"):
                    _prefilled_off_cnt += 1
                continue
            _ev = model.new_bool_var(f"ev_{m}_{t}")
            model.add(_ev <= b[m][t][3])
            _ev_m[t] = _ev
            ev_vars[(m, t)] = _ev
        _ev_sum = sum(_ev_m.values()) if _ev_m else 0
        # 離職者 partial=6 的「至少 1 天 OFF」必須是真 OFF,不能用額外 V 湊
        if _dep and _dep["partial_days"] == 6 and _ev_m:
            _p6 = list(range(_dep["full_weeks"] * 7, _dep["eff_days"]))
            _p6_ev = [_ev_m[t] for t in _p6 if t in _ev_m]
            if _p6_ev:
                model.add(sum(b[m][t][3] for t in _p6 if t not in leave_adjust_days_m) - sum(_p6_ev) >= 1)
        # Bug 3 三次修正:保存 ★ 名單人的資料,供下方「實際多拿 N 天 OFF」硬約束使用
        if nurse.get("uid") in _extra_off_uids:
            _extra_off_data_by_m[m] = (free_off, off_days)
        # 軟規則 E：人力不足時允許縮減應休天數（off_slack，最多 -2 天;離職者 =0）
        off_slack = model.new_int_var(0, _slack_max, f"off_slack_{m}")
        # 半職使用 slack 罰更重(讓 solver 優先填滿半職 quota,而非用 slack)
        _slack_pen_m = pen("SLACK_PENALTY_HALF", 1000) if is_ht else pen("SLACK_PENALTY_FULL", 200)
        off_slack_vars.append((m, off_slack, _slack_pen_m))
        _grp_begin(f"應休至少 {off_days} 天 — {nurse_name}")
        if "offdays" not in DEBUG_SKIP:
            model.add(sum(free_off) >= off_days - off_slack)  # 軟下限：最多縮減 SLACK_MAX_PER_NURSE 天
        # 超出應休天數的部分用高懲罰軟約束取代硬上限，避免供需差造成 INFEASIBLE
        # 全職過休比半職貴 → 讓 solver 優先把多餘 OFF 分給半職(填滿他們 quota),而非全職
        _grp_end()
        over_off = model.new_int_var(0, n, f"over_off_{m}")
        model.add(sum(free_off) <= off_upper + over_off)
        # 額外特休:OFF(=休假 − 額外V)不得超過基本配額(預填 OFF 本身已超過時以預填數為準);
        # 額外 V ≤ over_off(over_off 被最小化 ≈ 超出配額的天數)→ 額外 V 恰好 = 超出配額的部分
        if _ev_m:
            model.add(sum(free_off) - _ev_sum <= max(off_upper, _prefilled_off_cnt))
            model.add(_ev_sum <= over_off)
        _over_off_pen = pen("OVER_OFF_PENALTY_HALF", 300) if is_ht else pen("OVER_OFF_PENALTY_FULL", 1500)
        # 多餘 OFF 優先分配:本期想多放假的人,把罰值大幅下調 → solver 優先把多餘 OFF 塞給他
        _in_extra_off_list = nurse.get("uid") in _extra_off_uids
        if _in_extra_off_list:
            # Bug 3 三次修正(2026-12):改走 free_off 下界硬約束(見下方 EXTRA-OFF-HARD),
            # 不再用 over_off 作 proxy 的 reward(無效,因 over_off 是上界 slack 變數,
            # solver 可設 over_off>0 但 free_off 維持 quota → reward 空轉)。
            # 維持 over_off 懲罰折扣,鼓勵名單人多拿 OFF。
            _over_off_pen = max(5, _over_off_pen // 100)
        penalties.append(over_off * _over_off_pen)
        over_off_vars.append((m, over_off))
        # 「多餘 OFF 絕對不能多給」名單:OFF ≤ 應休天數、不排額外特休 V(額外 V ≤ over_off = 0)
        if nurse.get("uid") in _no_extra_off_uids:
            _a_nx = model.new_bool_var(f"a_no_extra_off_{m}")
            model.add(over_off == 0).only_enforce_if(_a_nx)
            assume_reg.append((_a_nx, f"多餘 OFF 不能多給(OFF ≤ {off_upper} 天) — {nurse_name}"))

        # ── H22 不足 8 天休時盡量一例一休:當 sum(free_off) ≤ 7(不含 LA)強制每週 OFF ≤ 2
        # 全職才套(半職應休本來就少,一例一休主要針對全職);離職者走 dep 專屬規則,跳過。
        # 多餘 OFF 名單的人:actual_off = 應休 + N ≥ 9,shortfall_m 自動為 0,不觸發(符合「集中多拿」)。
        _h22_shortfall_m = None
        if concentrate_shortfall and not is_ht and not _dep and "concentrate_shortfall" not in DEBUG_SKIP:
            _h22_shortfall_m = model.new_bool_var(f"h22_short_{m}")
            # sum(free_off) ≤ 7 iff _h22_shortfall_m = 1;≥ 8 iff = 0
            model.add(sum(free_off) <= 7).only_enforce_if(_h22_shortfall_m)
            model.add(sum(free_off) >= 8).only_enforce_if(_h22_shortfall_m.Not())

        # ── 硬規則 2：反向班禁止（統一時間軸：history 邊界併入同一組約束，不特判第一天）
        # 允許模式：E, OFF, D  /  N, OFF, E  /  N, OFF, OFF, D
        # 禁止模式（直接或插非 OFF 換班）：
        #   E→D：E 後 1 天不能是 D（需先有 1 天 OFF）
        #   N→E：N 後 1 天不能是 E（需先有 1 天 OFF）
        #   N→D：N 後 1 天或 2 天都不能是 D（需先有 2 天 OFF）
        def _imply_zero(cond, target_var):
            """cond 可能是歷史常數（0/1）或決策變數；target_var 必為決策變數（依呼叫端 range 保證）。"""
            if isinstance(cond, int):
                if cond == 1:
                    model.add(target_var == 0)
            else:
                model.add(target_var == 0).only_enforce_if(cond)

        _grp_begin(f"反向班禁止(E→D、N→E、N→D 要隔 OFF) — {nurse_name}")
        if no_reverse and "reverse" not in DEBUG_SKIP:
            for t in range(-1, n - 1):
                # E 後緊接 D 禁止（E→D 需要 1 天 OFF 間隔）
                _imply_zero(bx(m, t, 1), b[m][t+1][0])
                # N 後緊接 E 禁止（N→E 需要 1 天 OFF 間隔）
                _imply_zero(bx(m, t, 2), b[m][t+1][1])
                # N 後緊接 D 禁止（N→D 需要 2 天 OFF 間隔）
                _imply_zero(bx(m, t, 2), b[m][t+1][0])
            for t in range(-2, n - 2):
                # N 後第 2 天也不能是 D（1 天 OFF 不夠，要 2 天）
                _imply_zero(bx(m, t, 2), b[m][t+2][0])

        # ── 硬規則 3：每週至少一天應休（OFF 或半），LEAVE_ADJUST（V、員、喪⋯）不計入
        # 離職者:terminated_days_m 也排除(鎖定 OFF 不算進週應休)
        # partial=6 強制 1 OFF 的規則已在上方單獨處理,此處全跳過該部分週
        _grp_end()
        for wi, (ws, we) in enumerate(weeks):
            week_range = list(range(ws, we + 1))
            # 本週是否完全在離職日之後?若是,跳過(整週鎖 OFF,無需規則)
            if _dep and all(t in terminated_days_m for t in week_range):
                continue
            # 本週是否跨離職日(partial week)?若是,跳過每週應休規則
            # (partial=6 已單獨加硬規則;partial<6 無需強制;partial=7 = 完整在職週才套)
            if _dep and any(t in terminated_days_m for t in week_range):
                continue
            # 僅計算非 LEAVE_ADJUST 的天（LEAVE_ADJUST 不算應休）
            rest_eligible = [t for t in week_range if t not in leave_adjust_days_m and t not in terminated_days_m]
            if not rest_eligible:
                continue  # 整週都是 LEAVE_ADJUST，跳過
            # 計算本週「可自由調整」的天（非確認上班且非第一天鎖定上班）
            free_in_week = []
            for t in rest_eligible:
                key = (uid, cycle_dates[t])
                if key not in existing:
                    free_in_week.append(t)
                    continue
                row = existing[key]
                sh  = (row.get("shift") or "OFF")
                locked_work = (
                    (row.get("confirmed") and not overwrite_confirmed and sh not in REST_CODES and sh not in LEAVE_ADJUST)
                    or (lock_first_day and t == 0 and sh not in REST_CODES and sh not in LEAVE_ADJUST)
                )
                if not locked_work:
                    free_in_week.append(t)
            if free_in_week and "weekly_rest" not in DEBUG_SKIP and not is_ht:
                # 半職跳過:應休天數本來就多(part_off 預設 19),勞基法一例一休主要針對全職
                # 只算 OFF:額外特休 V 不能拿來湊一例一休(特休不能抵例假)
                week_rest_sum = sum(b[m][t][3] for t in rest_eligible) - sum(_ev_m[t] for t in rest_eligible if t in _ev_m)
                # 優化 #3:S2 與 S3 互斥(S3 ≥2 完全蘊涵 S2 ≥1,開 S3 就不建 S2)
                # 省掉 N 個 bool + N 條 reification + N 個 assume_reg 項(20人×4週=80項)
                if one_in_seven:
                    # S3 一例一休:每週至少 2 天休(硬規則)。湊不出時 INFEASIBLE
                    _a_s3 = model.new_bool_var(f"a_s3_{m}_{wi}")
                    model.add(week_rest_sum >= 2).only_enforce_if(_a_s3)
                    assume_reg.append((_a_s3, f"一例一休(每週≥2天休) — {nurse_name} 第{wi+1}週"))
                else:
                    # S2 每週至少 1 天休(僅當 S3 關閉時獨立生效)
                    _a_s2 = model.new_bool_var(f"a_s2_{m}_{wi}")
                    model.add(week_rest_sum >= 1).only_enforce_if(_a_s2)
                    assume_reg.append((_a_s2, f"每週至少1天休 — {nurse_name} 第{wi+1}週"))
                # H22 配套:shortfall 存在時,每週 OFF ≤ 2
                if _h22_shortfall_m is not None:
                    _a_h22 = model.new_bool_var(f"a_h22_{m}_{wi}")
                    model.add(week_rest_sum <= 2).only_enforce_if([_a_h22, _h22_shortfall_m])
                    assume_reg.append((_a_h22, f"不足8天休時每週≤2天OFF — {nurse_name} 第{wi+1}週"))
            # 否則整週鎖滿上班 → 跳過約束（異常偵測會在生成後標示警告）

        # ── 離職者 OFF 分布硬上限:每週 OFF <= 2 + bonus_wi,sum(bonus_wi) == holidays_in_service
        # 目的:避免 solver 把 holiday 的 +1 彈性全擠到一週(例如 W2 塞 4 OFF)
        # 純硬約束(不用 only_enforce_if + assume_reg):若 INFEASIBLE 不會爆 unsat core 搜尋
        # bonus 是 model int var,solver 自行決定 holiday 要放哪一週(含 partial)
        _grp_begin(f"離職者每週 OFF ≤ 2 天(+國定假日) — {nurse_name}")
        if _dep and "dep_bonus" not in DEBUG_SKIP:
            _hol = _dep.get("holiday_in_service", 0)
            _bonus_vars_m: list = []
            for wi, (ws, we) in enumerate(weeks):
                _week_t = [t for t in range(ws, we + 1) if t not in terminated_days_m]
                if not _week_t:
                    continue  # 整週都在離職後,跳過
                _week_rest = sum(
                    b[m][t][3] for t in _week_t if t not in leave_adjust_days_m
                ) - sum(_ev_m[t] for t in _week_t if t in _ev_m)   # 只算 OFF,額外 V 不受每週上限
                _bv = model.new_int_var(0, max(1, _hol), f"off_bonus_{m}_{wi}")
                model.add(_week_rest <= 2 + _bv)   # 純硬約束,不走 assume_reg
                _bonus_vars_m.append(_bv)
            if _bonus_vars_m:
                model.add(sum(_bonus_vars_m) == _hol)  # holiday 必須全消耗

        # ── 硬規則 4：每週 D/E/N 至多兩種班別（絕對硬性，不放寬）
        # 例外日造成的第三種班種，由上方「允許班種限制」放寬自由格來讓路，
        # 使自由格自動收斂為「例外班種 + 其中一種原班別」，維持本規則恆為 <=2
        _grp_end()
        for ws, we in weeks:
            has_D = model.new_bool_var(f"hasD_{m}_{ws}")
            has_E = model.new_bool_var(f"hasE_{m}_{ws}")
            has_N = model.new_bool_var(f"hasN_{m}_{ws}")
            model.add(sum(b[m][t][0] for t in range(ws, we+1)) >= 1).only_enforce_if(has_D)
            model.add(sum(b[m][t][0] for t in range(ws, we+1)) == 0).only_enforce_if(has_D.negated())
            model.add(sum(b[m][t][1] for t in range(ws, we+1)) >= 1).only_enforce_if(has_E)
            model.add(sum(b[m][t][1] for t in range(ws, we+1)) == 0).only_enforce_if(has_E.negated())
            model.add(sum(b[m][t][2] for t in range(ws, we+1)) >= 1).only_enforce_if(has_N)
            model.add(sum(b[m][t][2] for t in range(ws, we+1)) == 0).only_enforce_if(has_N.negated())
            _grp_begin(f"每週最多 2 種班別 — {nurse_name}")
            if "rule4" not in DEBUG_SKIP:
                model.add(has_D + has_E + has_N <= 2)

        # ── 連續上班上限(H9):視窗 max_consec+1 天內,工作 (D/E/N) ≤ max_consec
        # LA(V/員/喪/病⋯)與系統額外 V 一律算連續(勞基法:只有例假/休息日能中斷)
        # 啟用時:連續「上班類+LA」≤ max_consec,一旦達到必須有真 OFF 斷開
        # 注意:啟用會讓 solver 變慢明顯。
            _grp_end()
        # 2026-12-24 用戶規則(勞基法):只有例假/休息日(OFF/半)能中斷連續出勤;
        # 特休 V、病假、喪假、延休⋯ 一律計入連續天數。固定開啟,不再提供關閉選項。
        _include_la_consec = True
        _hist_raw = hist_raw_by_nurse.get(uid, ["OFF"] * HISTORY_DAYS)
        def _is_hist_la(hist_idx: int) -> int:
            if 0 <= hist_idx < HISTORY_DAYS:
                return 1 if _hist_raw[hist_idx] in LEAVE_ADJUST else 0
            return 0
        _grp_begin(f"連續上班 ≤ {max_consec} 天 — {nurse_name}")
        if "consec" not in DEBUG_SKIP:
            for t in range(-max_consec, n - max_consec):
                decision_terms = []
                hist_sum = 0
                la_add = 0
                for k in range(max_consec + 1):
                    _tt = t + k
                    for s in range(3):
                        val = bx(m, _tt, s)
                        if isinstance(val, int):
                            hist_sum += val
                        else:
                            decision_terms.append(val)
                    if _include_la_consec:
                        if _tt < 0:
                            la_add += _is_hist_la(_tt + HISTORY_DAYS)
                        elif _tt in leave_adjust_days_m:
                            la_add += 1
                        elif _tt in _ev_m:
                            decision_terms.append(_ev_m[_tt])   # 系統排的額外特休 V 也計入
                if decision_terms:
                    cap = max(0, max_consec - hist_sum - la_add)
                    model.add(sum(decision_terms) <= cap)

        # ── 一例一休（S3）：硬規則（上方 rest 區塊 week_rest_sum >= 2），此處不重複強制

        # ── 硬規則:全職每週期至少一次「連續 2 天 OFF」(可跨週但不跨週期,半職除外)
        # 定義 A:嚴格 OFF/半 (b[t][3]=1),LEAVE_ADJUST 天不算入配對
        _grp_end()
        _grp_begin(f"每週期至少一次連續 2 天 OFF — {nurse_name}")
        if not is_ht and "two_off" not in DEBUG_SKIP:
            _2off_pair_vars = []
            for t in range(n - 1):   # t+1 <= n-1,自動不跨週期
                # 2026-12-24:V/喪/員等放假類也算休假,可以湊連 2 休(鎖定格 b[3]=1)
                iso2 = model.new_bool_var(f"twooff_{m}_{t}")
                model.add(iso2 <= b[m][t][3])
                model.add(iso2 <= b[m][t + 1][3])
                model.add(iso2 >= b[m][t][3] + b[m][t + 1][3] - 1)
                _2off_pair_vars.append(iso2)
            if _2off_pair_vars:
                _a_2off = model.new_bool_var(f"a_2off_{m}")
                model.add(sum(_2off_pair_vars) >= 1).only_enforce_if(_a_2off)
                assume_reg.append((_a_2off, f"每週期至少一次連續 2 天 OFF — {nurse_name}"))
                # 額外獎勵:每多一次連續 2 天 OFF 獎勵 -TWO_OFF_EXTRA_REWARD
                # (重疊計:OFF-OFF-OFF 算 2 對,鼓勵 OFF 塊狀化)
                _extra_2off_reward = pen("TWO_OFF_EXTRA_REWARD", 350)
                if _extra_2off_reward > 0:
                    _extra_2off = model.new_int_var(0, len(_2off_pair_vars), f"extra_2off_{m}")
                    model.add(_extra_2off >= sum(_2off_pair_vars) - 1)
                    penalties.append(_extra_2off * (-_extra_2off_reward))

        # ── 軟規則:全職應休天數 > 8 時,盡量安排一次「連續 target 天 OFF」
        # target = weekly_max_off_auto(自動休連續上限),中間含 LA 不算、離職者/半職跳過
        # target <= 2 時已被上面「連 2 OFF」硬規則涵蓋,跳過(避免重複)
        _grp_end()
        _long_off_target = weekly_max_off_auto
        _no_long_off_pen = pen("NO_LONG_OFF_PENALTY", 1000)
        if (_no_long_off_pen > 0 and not is_ht and not _dep and off_days > 8
                and _long_off_target >= 3 and "long_off" not in DEBUG_SKIP):
            _long_off_vars = []
            for t in range(n - _long_off_target + 1):
                if any((t + k) in leave_adjust_days_m for k in range(_long_off_target)):
                    continue
                _lo = model.new_bool_var(f"longoff_{m}_{t}")
                # 只算真 OFF:系統額外特休 V 不算(2026-12-24)
                _lo_terms = [b[m][t + k][3] - _ev_m[t + k] if (t + k) in _ev_m else b[m][t + k][3]
                             for k in range(_long_off_target)]
                for _term in _lo_terms:
                    model.add(_lo <= _term)
                model.add(_lo >= sum(_lo_terms) - (_long_off_target - 1))
                _long_off_vars.append(_lo)
            if _long_off_vars:
                _has_long_off = model.new_bool_var(f"has_long_off_{m}")
                model.add(sum(_long_off_vars) >= 1).only_enforce_if(_has_long_off)
                # 優化 #21:penalty 為 (1 - bool) * pen,solver 天生想把 bool 設 1 省罰
                # 反向 reification(bool=0 強制 sum=0)冗餘(solver 從不想作弊設 0)→ 刪
                # 沒排出任何連續 target 天 OFF → 扣 _no_long_off_pen
                penalties.append((1 - _has_long_off) * _no_long_off_pen)

        # ── 首個週末不同時休：此規則已改為「護理師預班階段硬擋」（前端 NursePage 處理），
        #    自動排班不再受此約束（自動排班若給首週末雙休沒有問題）。

        # ── 規則 7：連續 OFF 總天數上限（半職護理師跳過，因應休天數多）
        _grp_begin(f"連續 OFF 總天數 ≤ {weekly_max_off_total} 天 — {nurse_name}")
        if not is_ht and "rule7" not in DEBUG_SKIP:
            for t in range(n - weekly_max_off_total):
                if any((t + k) in leave_adjust_days_m for k in range(weekly_max_off_total + 1)):
                    continue
                # 離職者:視窗內包含 terminated_days(鎖 OFF)→ 跳過此限制(視同連休既成事實)
                if any((t + k) in terminated_days_m for k in range(weekly_max_off_total + 1)):
                    continue
                # 若視窗內已鎖定的 OFF 超過上限（既成事實），跳過此限制
                locked_off_in_win = sum(
                    1 for k in range(weekly_max_off_total + 1)
                    if (t + k) in locked_off_days_m
                )
                if locked_off_in_win > weekly_max_off_total:
                    continue
                model.add(
                    sum(b[m][t + k][3] - (_ev_m[t + k] if (t + k) in _ev_m else 0)
                        for k in range(weekly_max_off_total + 1))
                    <= weekly_max_off_total
                )   # 只算真 OFF:系統額外特休 V 不算(2026-12-24)

        # ── 規則 6：自動休連續天數上限（半職護理師跳過）
        _grp_end()
        _grp_begin(f"系統自動排的連續 OFF ≤ {weekly_max_off_auto} 天 — {nurse_name}")
        if not is_ht and "rule6" not in DEBUG_SKIP:
            for t in range(n - weekly_max_off_auto):
                # 離職者:視窗跨 terminated_days → 跳過(視同連休既成事實,跟 rule7 一致)
                if any((t + k) in terminated_days_m for k in range(weekly_max_off_auto + 1)):
                    continue
                auto_off_win = [
                    (b[m][t+k][3] - _ev_m[t+k]) if (t+k) in _ev_m else b[m][t+k][3]   # 系統額外 V 不算(2026-12-24)
                    for k in range(weekly_max_off_auto + 1)
                    if (t+k) not in locked_off_days_m and (t+k) not in leave_adjust_days_m
                ]
                if len(auto_off_win) > weekly_max_off_auto:
                    model.add(sum(auto_off_win) <= weekly_max_off_auto)

        _grp_end()
        leave_adjust_per_m[m] = leave_adjust_days_m

    # ── Bug 5 修正(2026-12): Symmetry breaking。同屬性且無預填/mentor/離職差異的護理師
    # 在模型中完全可互換,solver 會枚舉 N! 對稱解浪費時間。對每群加 sum-based 排序:
    #   sum(x[a]) <= sum(x[b]) for a < b in same group
    # x[m][t] ∈ {0..3} (D/E/N/OFF),sum 代表「OFF 天數 + 班型加權」。這條件打破完全對稱排列。
    # 嚴格排除條件:任一方有 locked 格、mentor_uid、離職、或 history 不同 → 不加
    # (有這些差異表示兩人實際上不對稱,硬加排序可能壓成 INFEASIBLE)
    # 可用 env SKIP_SYMMETRY_BREAK=1 關閉
    if "symmetry" not in DEBUG_SKIP and not os.getenv("SKIP_SYMMETRY_BREAK"):
        from collections import defaultdict as _dd_sym
        _sym_groups = _dd_sym(list)
        for _m in range(M):
            _uid = nurses[_m].get("uid")
            # 離職者跳過(dep_info 讓他們參數不同)
            if _uid in dep_info:
                continue
            # 有預填鎖定 → 不對稱,跳過
            if _m in locked_shift_idx and len(locked_shift_idx[_m]) > 0:
                continue
            # 固定班(FIXED_SHIFT_MAP[attr] 不為 None)跳過:fix penalty 綁特定班 已非對稱
            _attr_m = nurses[_m].get("attr") or "輪班DEN"
            if FIXED_SHIFT_MAP.get(_attr_m) is not None:
                continue
            _key = (
                _attr_m,
                bool(nurses[_m].get("halftime", False)),
                nurses[_m].get("level") or "member",
                nurses[_m].get("mentor_uid"),
                tuple(hist_si[_m]),
            )
            _sym_groups[_key].append(_m)
        _sym_broken = 0
        for _grp in _sym_groups.values():
            if len(_grp) < 2:
                continue
            _grp_sorted = sorted(_grp)
            for _a, _b in zip(_grp_sorted, _grp_sorted[1:]):
                # sum(x[a][t]) <= sum(x[b][t]):打破完全對稱排列(弱排序)
                model.add(sum(x[_a][_t] for _t in range(n)) <= sum(x[_b][_t] for _t in range(n)))
                _sym_broken += 1
        if _sym_broken > 0:
            print(f"[SYMMETRY] 加 {_sym_broken} 條 sum-based 排序約束,打破同屬性護理師互換對稱")

    # ── 王不見王(forbidden_pairs):兩位護理師不能同一天同一班(或同一天)
    print(f"[FORBIDDEN_PAIRS] 讀到 {len(_forbidden_pairs_list)} 條", flush=True)
    if _forbidden_pairs_list and "forbidden_pairs" not in DEBUG_SKIP:
        _uid_to_m_fp = {nurses[_mm].get("uid"): _mm for _mm in range(M)}
        _fp_applied = 0
        for _p in _forbidden_pairs_list:
            _a_uid = _p.get("a_uid")
            _b_uid = _p.get("b_uid")
            if not _a_uid or not _b_uid or _a_uid == _b_uid:
                continue
            if _a_uid not in _uid_to_m_fp or _b_uid not in _uid_to_m_fp:
                continue
            _ma = _uid_to_m_fp[_a_uid]
            _mb = _uid_to_m_fp[_b_uid]
            _ps = _p.get("start_date") or cycle_dates[0]
            _pe = _p.get("end_date") or cycle_dates[-1]
            # 優化 #15:固定 same_shift + 兩人共同可排班種過濾(省掉不可能的班種約束)
            _a_attr = nurses[_ma].get("attr") or "輪班DEN"
            _b_attr = nurses[_mb].get("attr") or "輪班DEN"
            _a_allowed = set(SHIFT_ALLOWED.get(_a_attr, ["D","E","N"]))
            _b_allowed = set(SHIFT_ALLOWED.get(_b_attr, ["D","E","N"]))
            _common_shifts = _a_allowed & _b_allowed   # 兩人共同可排班種
            _si_letter_map = {"D":0, "E":1, "N":2}
            _common_si = [_si_letter_map[_s] for _s in _common_shifts if _s in _si_letter_map]
            _grp_end()
            _grp_begin(f"王不見王:{nurses[_ma].get('name')} × {nurses[_mb].get('name')} 不同天同班")
            for _t, _d in enumerate(cycle_dates):
                if not (_ps <= _d <= _pe):
                    continue
                # 預填已鎖的格 → 若衝突則讓路(預填優先)
                _a_locked = (_a_uid, _d) in existing and existing[(_a_uid, _d)].get("shift")
                _b_locked = (_b_uid, _d) in existing and existing[(_b_uid, _d)].get("shift")
                if _a_locked and _b_locked:
                    continue  # 兩邊都鎖了,無從約束
                # 只對共同可排班種建約束(不共同的班種他們本來就不可能同班)
                for _si in _common_si:
                    model.add(b[_ma][_t][_si] + b[_mb][_t][_si] <= 1)
            _fp_applied += 1
            _a_name = nurses[_ma].get("name") or _a_uid
            _b_name = nurses[_mb].get("name") or _b_uid
            _extra_rules_diag.append(f"⚔ 王不見王已套用:{_a_name} X {_b_name}")
            print(f"  [APPLY_PAIR] {_a_uid}(m={_ma}) ⚔ {_b_uid}(m={_mb}) 共同班種={sorted(_common_shifts)} {_ps}~{_pe}", flush=True)
        print(f"[FORBIDDEN_PAIRS] 套用 {_fp_applied}/{len(_forbidden_pairs_list)} 條", flush=True)
        if _forbidden_pairs_list and _fp_applied == 0:
            _extra_rules_diag.append(f"⚠ 王不見王讀到 {len(_forbidden_pairs_list)} 條但 0 條套用成功(檢查 nurse_uid 是否正確)")

    _grp_end()   # 結束最後一組王不見王
    # ── Feature #5 日期互斥(forbidden_date_pairs):兩組日期的 OFF 總和 ≤ 兩組相加/2
    # 格式:[{dates_a: ["2026-12-24","2026-12-25"], dates_b: ["2026-12-31","2027-01-01"],
    #        nurse_uids?: [uid...], label?: "過年禁雙"}]
    # 作用:單人在 A 組與 B 組內的 OFF 總數 ≤ floor((|A|+|B|)/2)
    #       nurse_uids 為空或缺省 → 套在全體(含新人)。LEAVE_ADJUST(V/員/喪) 等應休不算,只算 b[m][t][3]=OFF/半
    # 離職者:任一組日期在離職後,該天視為 OFF 必算入,維持公平性
    _forbidden_date_pairs_list = rules.get("forbidden_date_pairs", []) or []
    print(f"[FORBIDDEN_DATE_PAIRS] 讀到 {len(_forbidden_date_pairs_list)} 條", flush=True)
    if _forbidden_date_pairs_list and "forbidden_date_pairs" not in DEBUG_SKIP:
        _date_to_t = {_d: _t for _t, _d in enumerate(cycle_dates)}
        _fdp_applied = 0
        for _fdp in _forbidden_date_pairs_list:
            _da_raw = _fdp.get("dates_a") or []
            _db_raw = _fdp.get("dates_b") or []
            # 只保留在週期內的日期索引
            _da_t = [_date_to_t[_x] for _x in _da_raw if _x in _date_to_t]
            _db_t = [_date_to_t[_x] for _x in _db_raw if _x in _date_to_t]
            if not _da_t or not _db_t:
                print(f"  [SKIP] 空組或兩組無效日期:A={_da_raw} B={_db_raw}", flush=True)
                continue
            _cap = (len(_da_t) + len(_db_t)) // 2  # floor((|A|+|B|)/2)
            _target_uids = _fdp.get("nurse_uids") or []
            _label = _fdp.get("label") or f"日期互斥({len(_da_t)}+{len(_db_t)}→上限{_cap})"
            # 套在哪些 m:若 target_uids 空 → 全體(含新人、離職者);否則只套名單人
            if _target_uids:
                _target_uid_set = set(_target_uids)
                _target_m = [_mm for _mm in range(M) if nurses[_mm].get("uid") in _target_uid_set]
                _scope_str = f"{len(_target_m)} 位指定護理師"
            else:
                _target_m = list(range(M))
                _scope_str = f"全體 {M} 人"
            if not _target_m:
                print(f"  [SKIP] {_label}:套用對象為空", flush=True)
                continue
            # 加硬約束:sum(OFF on A+B) ≤ cap(用軟 + assume_reg,讓無解時能診斷)
            for _mm in _target_m:
                _off_sum_terms = [b[_mm][_t][3] for _t in (_da_t + _db_t)]
                _a_fdp = model.new_bool_var(f"a_fdp_{_fdp_applied}_{_mm}")
                model.add(sum(_off_sum_terms) <= _cap).only_enforce_if(_a_fdp)
                _nname = nurses[_mm].get("name") or nurses[_mm].get("uid")
                assume_reg.append((_a_fdp, f"{_label} — {_nname}(A+B OFF ≤ {_cap})"))
            _fdp_applied += 1
            _extra_rules_diag.append(f"🗓 日期互斥已套用:{_label},套用 {_scope_str}")
            print(f"  [APPLY_FDP] {_label} A={_da_raw} B={_db_raw} cap={_cap} scope={_scope_str}", flush=True)
        print(f"[FORBIDDEN_DATE_PAIRS] 套用 {_fdp_applied}/{len(_forbidden_date_pairs_list)} 條", flush=True)

    # ── 班別限制(shift_restrictions):某護理師某段日期若排上班只能是指定 work 班
    # 休假類(OFF/V/員/喪…)不受限;預填已鎖的格直接跳過(不覆蓋預填)
    # per-cell 班別限制表:SA polish 要讀這個,否則會把限制排好的 D 換成 attr 允許但限制禁的 E
    _sr_banned_cells: dict[tuple[int, int], set[int]] = {}
    print(f"[SHIFT_RESTRICTIONS] 讀到 {len(_shift_restrictions_list)} 條", flush=True)
    if _shift_restrictions_list and "shift_restrictions" not in DEBUG_SKIP:
        _uid_to_m = {nurses[_mm].get("uid"): _mm for _mm in range(M)}
        _applied_count = 0
        for _r in _shift_restrictions_list:
            _uid = _r.get("nurse_uid")
            if _uid not in _uid_to_m:
                print(f"  [SKIP] nurse_uid={_uid!r} 不在護理師名單", flush=True)
                continue
            _mm = _uid_to_m[_uid]
            _s_date = _r.get("start_date")
            _e_date = _r.get("end_date")
            if not _s_date or not _e_date:
                print(f"  [SKIP] {_uid} 缺日期 start={_s_date!r} end={_e_date!r}", flush=True)
                continue
            _allowed = set(_r.get("allowed_shifts") or [])
            if not _allowed:
                print(f"  [SKIP] {_uid} 無 allowed_shifts", flush=True)
                continue
            # 轉成 si 集合(0=D, 1=E, 2=N)
            _allowed_si = {SI[s] for s in _allowed if s in SI and SI[s] < 3}
            if not _allowed_si:
                print(f"  [SKIP] {_uid} allowed_shifts={_allowed} 無有效 work si", flush=True)
                continue
            _banned_si = {0, 1, 2} - _allowed_si
            _grp_begin(f"{nurses[_mm].get('name') or _uid} {int(_s_date[5:7])}/{int(_s_date[8:10])}~{int(_e_date[5:7])}/{int(_e_date[8:10])} 班別限制只能上 {'/'.join(c for c in ('D','E','N') if SI[c] in _allowed_si)}")
            _cells_touched = 0
            _cells_skipped_locked = 0
            for _t, _d in enumerate(cycle_dates):
                if not (_s_date <= _d <= _e_date):
                    continue
                # 預填已鎖的格跳過(預填優先)
                if (_uid, _d) in existing and existing[(_uid, _d)].get("shift"):
                    _cells_skipped_locked += 1
                    continue
                for _si in _banned_si:
                    model.add(b[_mm][_t][_si] == 0)
                # 同時記錄到 per-cell 禁班表,給後面 SA polish 用
                _sr_banned_cells.setdefault((_mm, _t), set()).update(_banned_si)
                _cells_touched += 1
            _grp_end()
            _applied_count += 1
            _n_name = nurses[_mm].get("name") or _uid
            _allowed_codes = [c for c in ("D","E","N") if SI[c] in _allowed_si]
            _extra_rules_diag.append(
                f"✦ 班別限制已套用:{_n_name} {_s_date}~{_e_date} 只能排 {'/'.join(_allowed_codes)}"
                f"(影響 {_cells_touched} 天"
                + (f",預填優先略過 {_cells_skipped_locked} 格" if _cells_skipped_locked else "")
                + ")"
            )
            print(f"  [APPLY] {_uid} m={_mm} {_s_date}~{_e_date} 只能={sorted(_allowed_si)} 禁={sorted(_banned_si)} → 影響 {_cells_touched} 天(略過 {_cells_skipped_locked} 預填格)", flush=True)
        print(f"[SHIFT_RESTRICTIONS] 套用 {_applied_count}/{len(_shift_restrictions_list)} 條", flush=True)
        if _shift_restrictions_list and _applied_count == 0:
            _extra_rules_diag.append(f"⚠ 班別限制讀到 {len(_shift_restrictions_list)} 條但 0 條套用成功(檢查 nurse_uid 與日期)")

    # ── 某天不要某班(avoid_shifts):空白格禁掉指定班,每格一個可點名條件(排不出時診斷會說「X M/D 不要E」)
    _avoid_applied = 0
    if _avoid_map and "avoid" not in DEBUG_SKIP:
        _uid_to_m_av = {nurses[_mm].get("uid"): _mm for _mm in range(M)}
        _code_si = {"D": 0, "E": 1, "N": 2, "OFF": 3}
        for _au, _dm in _avoid_map.items():
            _mm = _uid_to_m_av.get(_au)
            if _mm is None:
                continue
            _dep_av = dep_info.get(_au)
            for _t, _d in enumerate(cycle_dates):
                _codes = _dm.get(_d) or []
                if not _codes:
                    continue
                if _dep_av and _t >= _dep_av["eff_days"]:
                    continue
                if (_au, _d) in existing and existing[(_au, _d)].get("shift"):
                    continue   # 已有預班 → 以預班為準
                _lbl = f"{nurses[_mm].get('name') or _au} {int(_d[5:7])}/{int(_d[8:10])} 不要{'、'.join(_codes)}"
                _a_av = model.new_bool_var(f"a_avoid_{_mm}_{_t}")
                for _c in _codes:
                    model.add(b[_mm][_t][_code_si[_c]] == 0).only_enforce_if(_a_av)
                assume_reg.append((_a_av, _lbl))
                _avoid_applied += 1
        print(f"[AVOID] 套用 {_avoid_applied} 格「不要某班」", flush=True)

    # ── 預約 OFF 前一天盡量不排 N(軟規則,scheduling.preoff_no_n 預設開)
    #   大夜 N 跨到隔天早上,會吃掉預約 OFF 那天的 8 小時。只套用:
    #   ① 預填 OFF/半 且是連續預約休假的第一天 ② 前一天是空白格(系統決定) ③ 此人能排 D 或 E(純 N 不套)
    _preoff_cells: list = []   # (m, t_prev, t_off)
    if bool(scheduling.get("preoff_no_n", True)) and "preoff" not in DEBUG_SKIP:
        PREOFF_N_PENALTY = pen("PREOFF_N_PENALTY", 20000)
        for _mm in range(M):
            _uid_po = nurses[_mm].get("uid")
            _allowed_po = SHIFT_ALLOWED.get(nurses[_mm].get("attr") or "輪班DEN", WORK_SHIFTS)
            if not any(c in ("D", "E") for c in _allowed_po) or "N" not in _allowed_po:
                continue
            _dep_po = dep_info.get(_uid_po)
            for _t in range(1, len(cycle_dates)):
                if _dep_po and _t >= _dep_po["eff_days"]:
                    break
                _row = existing.get((_uid_po, cycle_dates[_t]))
                if not _row or _row.get("shift") not in ("OFF", "半"):
                    continue
                _prev = existing.get((_uid_po, cycle_dates[_t - 1]))
                if _prev and _prev.get("shift"):
                    continue
                penalties.append(PREOFF_N_PENALTY * b[_mm][_t - 1][2])
                _preoff_cells.append((_mm, _t - 1, _t))
        print(f"[PREOFF] 預約 OFF 前一天盡量不排 N:{len(_preoff_cells)} 格", flush=True)

    # ── 硬規則 1：每班每日剛好 req 人；S11/S12（每班至少 1 leader、至少 2 leader/second）為硬規則，人力不足時會 INFEASIBLE
    # 新人不算 leader/second 人力（H15）：與下方 S11/S12 constraint 排除新人一致
    leaders = [i for i, n in enumerate(nurses) if n.get("level") == "leader" and i not in trainee_set]
    # 「資深」= leader + second,D/E/N 班統一池(third 層級已移除)
    seniors = [i for i, n in enumerate(nurses) if n.get("level") in ("leader", "second") and i not in trainee_set]
    seconds_d = seniors
    seconds_en = seniors
    seconds = seniors

    def _level_active_on_day(m: int, t: int) -> bool:
        """nurse m 的 level 在 day t 是否已生效。
        users.level_effective_from = None/空 → 整期生效(等同舊行為);
        users.level_effective_from = "YYYY-MM-DD" → cycle_dates[t] >= 該日期才算 leader/second,之前視為 member。"""
        eff = nurses[m].get("level_effective_from")
        if not eff:
            return True
        return cycle_dates[t] >= eff

    SHIFT_ALLOWED_MAP = {
        "固定D": ["D"], "固定E": ["E"], "固定N": ["N"],
        "輪班DE": ["D", "E"], "輪班EN": ["E", "N"], "輪班DN": ["D", "N"], "輪班DEN": ["D", "E", "N"],
    }
    _WORK_SHIFTS_LIST = ["D", "E", "N"]
    # 各班別有能力上班的 leader/second 清單（用於檢查可行性）
    _capable_leaders = {
        si: [m for m in leaders if _WORK_SHIFTS_LIST[si] in SHIFT_ALLOWED_MAP.get(nurses[m].get("attr") or "輪班DEN", _WORK_SHIFTS_LIST)]
        for si in range(3)
    }
    # 各班「資深」池:D/E/N 統一用 leader+second(third 層級已移除)
    _seniors_by_si = {0: seniors, 1: seniors, 2: seniors}
    _capable_seconds = {
        si: [m for m in _seniors_by_si[si] if _WORK_SHIFTS_LIST[si] in SHIFT_ALLOWED_MAP.get(nurses[m].get("attr") or "輪班DEN", _WORK_SHIFTS_LIST)]
        for si in range(3)
    }
    # 硬約束（人力不足時會導致 INFEASIBLE，於下方失敗診斷會提示 leader/second 不足）：
    #   S11：每班每日至少 1 位 leader
    #   S12：每班每日至少 2 位 leader/second（受當班需求上限 min(2, req)）

    # 硬規則 1：每班每日剛好 req 人（req==0 同樣加入，防止 solver 自由分配無需求班別）
    # 預填/確認格可能與需求人數矛盾 → 改為高懲罰軟約束，偏差於生成後回報警告
    # S1 每班每日人數：硬規則（恰好符合需求）。若因預填/已確認資料湊不齊，
    # 會生成失敗並由下方失敗診斷（人數超標 / 各班可排人數不足）提示原因。
    demand_dev_vars: list[tuple[int, int, object, object]] = []  # 保留供下游相容（硬規則下為空）
    _snames_diag = ["白班D", "小夜E", "大夜N"]
    if "demand" not in DEBUG_SKIP:
        for t in range(n):
            for si, req in [(0, day_d[t]), (1, day_e[t]), (2, day_n[t])]:
                # 排除行政班格（視同 D 但不佔臨床人力；行政班只落在 D，E/N 不受影響）
                _terms = [b[m][t][si] for m in range(M) if (m, t) not in admin_cells and m not in trainee_set]
                _a_s1 = model.new_bool_var(f"a_s1_{t}_{si}")
                model.add(sum(_terms) == req).only_enforce_if(_a_s1)
                assume_reg.append((_a_s1, f"{_snames_diag[si]}需恰好{req}人（不含行政班）— {cycle_dates[t]}"))

    # ── 軟規則：順班目標 + 固定班偏離懲罰 + leader/second 出勤偏好
    FIX_PENALTY = pen("FIX_PENALTY", 1200)
    # 固定班最多允許偏離的格數（硬上限），由「允許固定班偏離」規則控制：
    #   勾選(allow_fixed_deviation=True)＝最多偏離 2 格；未勾＝0（固定班完全不可偏離）。
    # fair（公平優先版）一律嚴格 0（固定D只排D）；逃生閥 FAIR_FIX_DEV 可放寬 fair。
    _allow_fixed_dev = bool(scheduling.get("allow_fixed_deviation", True))
    FIX_MAX_DEVIATION = int(os.getenv("FAIR_FIX_DEV", "0")) if profile == "fair" else (2 if _allow_fixed_dev else 0)
    # S11/S12 leader/second 需求已改硬規則(line ~1025, 1033);軟罰版已移除(2026-12)。
    for t in range(n):
        for si in range(3):
            req = [day_d[t], day_e[t], day_n[t]][si]
            if req == 0:
                continue  # 需求為 0，跳過
            # S11 每班每日至少 1 位 leader（硬規則）；排除行政班（行政班 leader 不算臨床帶班）
            # level_effective_from 未到的人該天不算 leader(例:2/1 才升 second,1/31 之前視為 member)
            cl = [m for m in _capable_leaders[si] if _level_active_on_day(m, t)]
            if cl and "leader" not in DEBUG_SKIP:
                _terms11 = [b[m][t][si] for m in cl if (m, t) not in admin_cells and m not in trainee_set]
                _a_s11 = model.new_bool_var(f"a_s11_{t}_{si}")
                model.add(sum(_terms11) >= 1).only_enforce_if(_a_s11)
                assume_reg.append((_a_s11, f"{_snames_diag[si]}至少1位leader（不含行政班）— {cycle_dates[t]}"))
            # S12 每班每日至少 2 位 leader/second（硬規則，受當班需求上限 min(2, req)）；排除行政班
            cs = [m for m in _capable_seconds[si] if _level_active_on_day(m, t)]
            if len(cs) >= 2 and not ({"second", f"second@{cycle_dates[t]}", f"second#{_WORK_SHIFTS_LIST[si]}"} & DEBUG_SKIP):
                target_s = min(2, req)
                _terms12 = [b[m][t][si] for m in cs if (m, t) not in admin_cells and m not in trainee_set]
                _a_s12 = model.new_bool_var(f"a_s12_{t}_{si}")
                model.add(sum(_terms12) >= target_s).only_enforce_if(_a_s12)
                assume_reg.append((_a_s12, f"{_snames_diag[si]}至少{target_s}位leader/second（不含行政班）— {cycle_dates[t]}"))
    # ── 新人跟隨導師（軟性）：新人每天盡量與導師同班；新人自己的預班/請假已鎖為硬、
    #    每週剛好2休等規則照常。衝突時求解器彈性偏離幾天（用戶確認做法A：新人自己的休算進其2天週休）。
    # 診斷：印出 mentor_of 對應（協助 debug「新人沒跟老師」問題）
    if mentor_of:
        print(f"[MENTOR] 共 {len(mentor_of)} 對「新人→導師」對應,每天不同班罰 {MENTOR_FOLLOW_PENALTY}:")
        for _ti, _mj in mentor_of.items():
            print(f"  {nurses[_ti].get('name','?')} → {nurses[_mj].get('name','?')}")
    elif trainee_set:
        print(f"[MENTOR] 共 {len(trainee_set)} 位新人,但無有效導師對應（mentor_uid 可能空或指向行政人員/新人）")
    # 優化 #11:鎖定格的 mentor_diff 常數化
    # - 兩邊都鎖 → 直接查常數(同班 skip,不同班直接加常數罰)
    # - 單邊鎖 → 用 (1 - b[other][t][locked_si]) 線性表達式,省掉 _mdiff bool + 2 條 reification
    # - 都是變數 → 原邏輯(reification 必要)
    _mentor_const_pen = 0   # 累積「兩邊都鎖且不同」的常數罰
    for _ti, _mj in mentor_of.items():
        _ti_lk = locked_shift_idx.get(_ti, {})
        _mj_lk = locked_shift_idx.get(_mj, {})
        for t in range(n):
            _ti_v = _ti_lk.get(t)
            _mj_v = _mj_lk.get(t)
            if _ti_v is not None and _mj_v is not None:
                # 兩邊都鎖:同班不罰,不同班累積常數
                if _ti_v != _mj_v:
                    _mentor_const_pen += MENTOR_FOLLOW_PENALTY
                continue
            if _ti_v is not None:
                # _ti 鎖,_mj 為變數:相同時 b[_mj][t][_ti_v]=1 → 1-b=0(不罰),不同時 1-b=1(罰)
                penalties.append((1 - b[_mj][t][_ti_v]) * MENTOR_FOLLOW_PENALTY)
                continue
            if _mj_v is not None:
                penalties.append((1 - b[_ti][t][_mj_v]) * MENTOR_FOLLOW_PENALTY)
                continue
            # 兩邊都是變數:保留 reification(必要)
            _mdiff = model.new_bool_var(f"mentor_diff_{_ti}_{t}")
            model.add(x[_ti][t] != x[_mj][t]).only_enforce_if(_mdiff)
            model.add(x[_ti][t] == x[_mj][t]).only_enforce_if(_mdiff.negated())
            penalties.append(_mdiff * MENTOR_FOLLOW_PENALTY)
    if _mentor_const_pen > 0:
        penalties.append(_mentor_const_pen)

    # off_slack 懲罰(每人不同 penalty:半職 1000、全職 200,讓 solver 更努力給半職滿 OFF)
    for _, slack_var, _spen in off_slack_vars:
        penalties.append(slack_var * _spen)
    # 軟規則 E：off_slack 公平分配，懲罰最大與最小差距（避免集中同一人）
    # 離職者排除:他們 slack=0 固定,不應參與公平性比較
    _non_term_slack_vars = [(m_i, sv, p) for (m_i, sv, p) in off_slack_vars
                            if nurses[m_i].get("uid") not in dep_info]
    # Bug 7 修正(2026-12):_sk_ub=0 時 _max_sk/_min_sk domain=[0,0],SKILL_SPREAD_PENALTY 乘 0 永遠 0,
    # 使用者在 UI 調此 penalty 感覺無效。加 guard:只有啟用 SLACK_MAX_PER_NURSE 才建變數 + penalty。
    if _non_term_slack_vars:
        _sk_ub = max(0, pen("SLACK_MAX_PER_NURSE", 0))
        if _sk_ub > 0:
            _max_sk = model.new_int_var(0, _sk_ub, "max_off_slack")
            _min_sk = model.new_int_var(0, _sk_ub, "min_off_slack")
            for _, sv, _ in _non_term_slack_vars:
                model.add(_max_sk >= sv)
                model.add(_min_sk <= sv)
            # 優化 #20:_sk_spread 原為別名 int_var,改用線性表達式(省 1 int_var + 1 等式)
            _SK_SPREAD_BASE = pen("SKILL_SPREAD_PENALTY", 400)
            penalties.append((_max_sk - _min_sk) * int(_SK_SPREAD_BASE * FAIR_MULT))
            # 方案 C:實驗性硬約束 slack 差 ≤ N(default 0=關;1=強制大家 slack 最多差 1 天)
            # 離職者已排除在集合外
            _slack_hard_cap = pen("SLACK_SPREAD_HARD_CAP", 0)
            if _slack_hard_cap > 0:
                _a_sk_hard = model.new_bool_var("a_slack_spread_hard")
                model.add(_max_sk - _min_sk <= _slack_hard_cap).only_enforce_if(_a_sk_hard)
                assume_reg.append((_a_sk_hard, f"slack 差 ≤ {_slack_hard_cap}(SLACK_SPREAD_HARD_CAP)"))
                print(f"[SLACK-HARD] 硬約束啟用(排除 {len(dep_info)} 位離職者):max_slack - min_slack ≤ {_slack_hard_cap}")

    # ── 人力過剩時平均多放:over 差 ≤ N 硬約束(鏡像 SLACK_SPREAD_HARD_CAP)
    # 排除「多餘 OFF 分配」名單人(他們本來就是要多放,不受公平限制)
    # 也排除離職者(terminated_days_m 鎖 OFF,不算公平比較對象)
    _over_hard_cap = pen("OVER_SPREAD_HARD_CAP", 0)
    if _over_hard_cap > 0 and over_off_vars:
        _non_excl_overs = [ov for (m_i, ov) in over_off_vars
                           if nurses[m_i].get("uid") not in _extra_off_uids
                           and nurses[m_i].get("uid") not in dep_info]
        if len(_non_excl_overs) >= 2:
            _max_ov = model.new_int_var(0, n, "max_over_off")
            _min_ov = model.new_int_var(0, n, "min_over_off")
            for _ov in _non_excl_overs:
                model.add(_max_ov >= _ov)
                model.add(_min_ov <= _ov)
            _a_ov_hard = model.new_bool_var("a_over_spread_hard")
            model.add(_max_ov - _min_ov <= _over_hard_cap).only_enforce_if(_a_ov_hard)
            assume_reg.append((_a_ov_hard, f"over 差 ≤ {_over_hard_cap}(OVER_SPREAD_HARD_CAP,排除名單人+離職者)"))
            print(f"[OVER-HARD] 硬約束啟用(排除 {len(_extra_off_uids)} 位名單人、{len(dep_info)} 位離職者):max_over - min_over ≤ {_over_hard_cap}")

    # ── 多餘 OFF 名單人「至少多拿 N 天 OFF」硬約束
    # Bug 3 三次修正(2026-12):舊版用 `over_off >= N` 作硬約束失效 —
    #   `free_off <= off_upper + over_off` 是上界,solver 可設 over_off=1 但 free_off=10
    #   (slack 變數滿足下限,實際 OFF 天數仍是 quota) → ★ 根本沒多拿假。
    # 改成:直接對 free_off 加下界 `sum(free_off) >= off_days + N`,強綁實際 OFF 天數。
    # 保留 assume_reg 機制:人力真擠不出來時 solver 可釋放此約束並顯示 INFEASIBLE core。
    if _extra_off_data_by_m and _extra_off_uids:
        _extra_off_min = pen("EXTRA_OFF_MIN_DAYS", 1)
        if _extra_off_min > 0:
            for m_i, (_free_off_m, _off_days_m) in _extra_off_data_by_m.items():
                _uid_here = nurses[m_i].get("uid")
                if _uid_here not in _extra_off_uids:
                    continue
                # per-uid N:問卷填 1~3,沒填的走全域 default EXTRA_OFF_MIN_DAYS
                _n_days = int(_extra_off_days_by_uid.get(_uid_here, _extra_off_min))
                _n_days = max(1, min(3, _n_days))  # 強制範圍 1~3
                if not _free_off_m:
                    continue
                _nname = nurses[m_i].get("name") or nurses[m_i].get("uid")
                _a_eo = model.new_bool_var(f"a_extra_off_direct_{m_i}")
                model.add(sum(_free_off_m) >= _off_days_m + _n_days).only_enforce_if(_a_eo)
                assume_reg.append((_a_eo, f"{_nname} 實際多拿至少 {_n_days} 天 OFF(多餘OFF名單硬約束)"))
            # 診斷:列出每位名單人實際強制的 N(問卷填的)
            _diag_each = ", ".join(
                f"{nurses[_mi].get('name') or _uid}={_extra_off_days_by_uid.get(_uid, _extra_off_min)}天"
                for _mi, _uid in [(_mi2, nurses[_mi2].get("uid")) for _mi2 in _extra_off_data_by_m]
                if _uid in _extra_off_uids
            )
            print(f"[EXTRA-OFF-HARD] 名單人 free_off ≥ off_days+N 硬約束啟用({len(_extra_off_uids)} 位):{_diag_each}")

    # ── 硬規則 H18 應休優先(前端「休假規則」勾選控制,default True)
    _off_priority_enabled = bool(scheduling.get("off_priority", True))
    if _off_priority_enabled and off_slack_vars and over_off_vars and "off_priority" not in DEBUG_SKIP:
        _sum_slack = sum(sv for _, sv, _ in off_slack_vars)
        _sum_over  = sum(ov for _, ov in over_off_vars)
        _any_slack = model.new_bool_var("any_slack_off")
        _any_over  = model.new_bool_var("any_over_off")
        model.add(_sum_slack >= 1).only_enforce_if(_any_slack)
        model.add(_sum_slack == 0).only_enforce_if(_any_slack.negated())
        model.add(_sum_over >= 1).only_enforce_if(_any_over)
        model.add(_sum_over == 0).only_enforce_if(_any_over.negated())
        _a_off_pri = model.new_bool_var("a_off_priority")
        model.add(_any_slack + _any_over <= 1).only_enforce_if(_a_off_pri)
        assume_reg.append((_a_off_pri, "應休優先 — 有人未休滿卻有人超休"))

    # ── H7 雙週期比例硬上限:讀「管理員手動輸入」的上週期各護理師 D/E/N 計數
    # 儲存位置:rules.data.prev_cycle_counts = { uid: {D, E, N} }
    # 管理員在「手動填寫」tab 的「上週期」按鈕下輸入,不自動 sync DB shifts
    _dual_cap = pen("RATIO_CAP_DAYS_DUAL", 3)
    _prev_cycle_counts: dict[str, list[int]] = {}   # {uid: [d, e, n]}
    if _dual_cap > 0:
        _raw_pc = rules.get("prev_cycle_counts") or {}
        for uid_r, cnts in _raw_pc.items():
            if not isinstance(cnts, dict):
                continue
            d_v = int(cnts.get("D") or 0)
            e_v = int(cnts.get("E") or 0)
            n_v = int(cnts.get("N") or 0)
            if d_v + e_v + n_v > 0:
                _prev_cycle_counts[uid_r] = [d_v, e_v, n_v]
        print(f"[H7-DUAL] 讀 rules.prev_cycle_counts:{len(_prev_cycle_counts)} 人有手動輸入的上週期資料")

    # 收集全體孤立日 bool vars（供 ISOLATED_MAX_TOTAL 硬上限使用）
    _all_iso_vars: list = []
    _all_dsw_vars: list = []   # 全體「沒休就換」變數(給 H28 總數硬上限)
    for m in range(M):
        attr = nurses[m].get("attr") or "輪班DEN"
        fixed_si = FIXED_SHIFT_MAP.get(attr)
        la_set = leave_adjust_per_m.get(m, set())
        # ★ 2026-12-18 bug fix:本迴圈原本沿用前一個迴圈殘留的 uid / is_ht / nurse_name(= 名單最後一人),
        #   導致孤立日檢查範圍、半職判斷、規則標籤全用錯人(最後一人若是離職者,1/17 後孤立日全沒檢查)
        uid = nurses[m]["uid"]
        is_ht = bool(nurses[m].get("halftime", False))
        nurse_name = nurses[m].get("name") or uid

        # ── 班次比例偏差懲罰（C-2）：班種差值法，±1 天彈性
        # 直接懲罰班種之間的差值，不依賴固定工作天數目標
        # 當 off_slack 被啟用時工作天增加，差值約束仍能維持比例平衡
        # 另設硬上限：全職、半職每班種偏差皆 ≤ ±2 天（預填鎖定已超過時自動讓路）
        DIST_PENALTY = int(pen("DIST_PENALTY", 1000) * FAIR_MULT)
        _is_ht_m = bool(nurses[m].get("halftime"))
        _cap_days = pen("RATIO_CAP_DAYS", 5)   # H13 比例硬上限;env 可覆蓋(2 較嚴、4-5 較鬆)
        _locked_cnt = locked_si_counts_per_m.get(m, [0, 0, 0])
        _total_d  = sum(b[m][t][0] for t in range(n))
        _total_e  = sum(b[m][t][1] for t in range(n))
        _total_nv = sum(b[m][t][2] for t in range(n))
        _uid_m = nurses[m]["uid"]
        _ov_m  = ratio_overrides.get(_uid_m, {})
        # ratio 用 attr-specific key(de_d/dn_n/den_e...),ratio_overrides 用 generic key(D/E/N)
        # 舊版 bug:_r("D") 只讀 ratio.get("D") 拿不到 dn_d 等 → 所有比例退化為 1:1(嚴重)
        def _r(attr_key: str, generic_key: str) -> int:
            v = _ov_m.get(generic_key)          # 1. 個人覆蓋(generic key,同前端 UI)
            if v is None:
                v = ratio.get(attr_key)         # 2. 全體 ratio(attr-specific key)
            return max(1, int(v) if v is not None else 1)

        def _add_pair_penalty(va, ra, vb, rb, label, locked_a=0, locked_b=0, prev_a=0, prev_b=0):
            """懲罰 |va*rb - vb*ra|,tol = ra+rb-1(1:1 時 tol=1);
            單月硬上限 |diff| ≤ cap_days*(ra+rb),鎖定格已超過則放寬。
            雙月「軟」約束(若 _dual_cap>0 且有上月資料):
              solver 盡量 |prev_diff + diff| ≤ _dual_cap*(ra+rb),超出以 slack 罰 H14_SOFT_PENALTY,
              避免上月極端 → 本月完全無法補償 → INFEASIBLE 的情況"""
            tol  = ra + rb - 1
            # 優化 #8:diff 原為別名 int_var,改用線性表達式(省 1 個 int_var + 1 條等式)
            diff_expr = va * rb - vb * ra
            dev  = model.new_int_var(0, n * max(ra, rb), f"pdev_{label}")
            model.add(dev >= diff_expr - tol)
            model.add(dev >= -diff_expr - tol)
            # 單位正規化(2026-12-24 用戶定案):以比例較小的一項為 1,
            # 每單位罰 ÷ min(ra, rb) → 每偏 1 天 = 罰值 × (ra+rb)/min(ra,rb)(例 2:3 = 2.5 單位、2:4 與 1:2 相同)
            _unit_g = max(1, min(ra, rb))
            penalties.append(dev * max(1, round(DIST_PENALTY / _unit_g)))
            # 單月硬上限（±cap_days 天,換算差值尺度）;鎖定既成事實已超過時讓路
            hard_cap = _cap_days * (ra + rb)
            locked_diff = abs(locked_a * rb - locked_b * ra)
            hard_cap = max(hard_cap, locked_diff)
            _grp_begin(f"班次比例硬上限(差 ≤ {hard_cap}) — {nurse_name}")
            model.add(diff_expr <= hard_cap)
            model.add(diff_expr >= -hard_cap)
            _grp_end()
            # H14 雙月「軟」約束:超出時以 slack 罰,不 INFEASIBLE(方案 A:硬撐不住就盡力補)
            if _dual_cap > 0 and (prev_a > 0 or prev_b > 0):
                prev_diff = prev_a * rb - prev_b * ra   # 常數
                dual_hard = _dual_cap * (ra + rb)
                _big = n * max(ra, rb) + abs(prev_diff) + dual_hard + 1
                _dual_over  = model.new_int_var(0, _big, f"dover_{label}")
                _dual_under = model.new_int_var(0, _big, f"dunder_{label}")
                # diff + prev_diff <=  dual_hard + over
                # diff + prev_diff >= -dual_hard - under
                model.add(diff_expr <=  dual_hard - prev_diff + _dual_over)
                model.add(diff_expr >= -dual_hard - prev_diff - _dual_under)
                _h14_pen = pen("H14_SOFT_PENALTY", 3000)
                if _h14_pen > 0:
                    penalties.append((_dual_over + _dual_under) * max(1, round(_h14_pen / _unit_g)))

        # 上週期各班種計數(供雙週期硬上限用)
        _pc_raw = _prev_cycle_counts.get(_uid_m, [0, 0, 0])
        # 方案 B:跨 attr 偵測 —— 若上月有本月 attr 不允許的班種(用戶換 attr),H14 不套用
        # 例:上月 attr=DN(D=3, N=17),本月 attr=DE → 上月 N=17 本月不允許 → 跳過 H14 避免 INFEASIBLE
        _this_allowed_shifts = set(SHIFT_ALLOWED.get(attr, ["D","E","N"]))
        _prev_shifts_present = set()
        if _pc_raw[0] > 0: _prev_shifts_present.add("D")
        if _pc_raw[1] > 0: _prev_shifts_present.add("E")
        if _pc_raw[2] > 0: _prev_shifts_present.add("N")
        _cross_attr = bool(_prev_shifts_present - _this_allowed_shifts)
        if _cross_attr and _dual_cap > 0 and attr in ("輪班DE","輪班DN","輪班EN","輪班DEN"):
            # 方案 C1(2026-12-24 用戶定案):跨 attr 補償 =「兩期合計目標 ± dual_cap」
            # 只對兩期共同的班種 s:
            #   兩期目標 = 上期上班天數 × 上期 s 比例 + 本期上班天數 × 本期 s 比例
            #   (上期 attr 由上期出現的班種推回;比例讀個人覆蓋 > 全體設定;本期上班天數用決策變數)
            #   軟約束 |上期 s + 本期 s − 兩期目標| ≤ dual_cap,超出每天罰 H14_SOFT_PENALTY ×(本期比例和)
            # 例:盧玟均 上期 DE(1:2) D11 E8、本期 DN(1:2) 上 18 天 → 目標 37×1/3=12.3,±3 → 兩期 D 10~15 → 本期 D 0~4
            _common_shifts = _prev_shifts_present & _this_allowed_shifts
            _h14_pen_c1 = pen("H14_SOFT_PENALTY", 3000)
            _si_map = {"D":0, "E":1, "N":2}
            _b_map = {0: _total_d, 1: _total_e, 2: _total_nv}
            _prev_code = "".join(k for k in "DEN" if k in _prev_shifts_present)
            _this_code = "".join(k for k in "DEN" if k in _this_allowed_shifts)
            def _shares(code: str) -> dict:
                if len(code) == 1:
                    return {code: 1.0}
                w = {k: _r(f"{code.lower()}_{k.lower()}", k) for k in code}
                tot = sum(w.values())
                return {k: w[k] / tot for k in code}
            _sp = _shares(_prev_code)
            _st_w = {k: _r(f"{_this_code.lower()}_{k.lower()}", k) for k in _this_code}
            _st_den = sum(_st_w.values())
            _prev_work_total = sum(_pc_raw)
            _W_this = _total_d + _total_e + _total_nv
            if _common_shifts and _h14_pen_c1 > 0:
                print(f"[H14-C1] {nurse_name} 跨 attr(上月 {_prev_code} → 本月 {attr}),對共同班種 {sorted(_common_shifts)} 做兩期合計補償")
                _SC = 10 * _st_den   # 放大成整數尺度
                for _s in sorted(_common_shifts):
                    _si = _si_map[_s]
                    _prev_target = _prev_work_total * _sp.get(_s, 0.0)
                    # expr/_SC = 上期 s + 本期 s − (上期目標 + 本期上班 × 本期比例) = 兩期偏差天數
                    _const = int(round(_SC * (_pc_raw[_si] - _prev_target)))
                    _expr = _SC * _b_map[_si] - 10 * _st_w[_s] * _W_this + _const
                    _bound = _SC * _dual_cap
                    _big = _SC * (n + _prev_work_total + 1)
                    _c1_over = model.new_int_var(0, _big, f"c1_over_{m}_{_s}")
                    _c1_under = model.new_int_var(0, _big, f"c1_under_{m}_{_s}")
                    model.add(_expr <= _bound + _c1_over)
                    model.add(_expr >= -_bound - _c1_under)
                    # 每偏 1 天 = 罰值 × 本期比例和 ÷ 本期最小比例(同 S4/H14 單位正規化)
                    penalties.append((_c1_over + _c1_under) * max(1, round(_h14_pen_c1 / (10 * max(1, min(_st_w.values()))))))
                    print(f"[H14-C1]   {_s}: 上月 {_pc_raw[_si]} 天(上月目標 {_prev_target:.1f}),本月比例 {_st_w[_s]}/{_st_den},兩期 ±{_dual_cap}")
            _pc = [0, 0, 0]   # 仍跳過 pair-based H14 避免疊加(C1 已補償)
        elif _cross_attr:
            print(f"[H14] {nurse_name} 跨 attr(上月{sorted(_prev_shifts_present)} vs 本月 attr={attr} 允許{sorted(_this_allowed_shifts)}),不套 H14")
            _pc = [0, 0, 0]
        else:
            _pc = _pc_raw
        # 離職者:H7/H14 比例硬上限跳過(樣本數太少,比例無意義,且會造成 INFEASIBLE)
        _is_departing = nurses[m].get("uid") in dep_info
        if _is_departing:
            print(f"[RATIO] {nurse_name} 離職者,跳過比例檢查(H7/H14)")
        elif attr == "輪班DE":
            _rd, _re = _r("de_d","D"), _r("de_e","E")
            print(f"[RATIO] {nurse_name} attr={attr} D:E = {_rd}:{_re}")
            _add_pair_penalty(_total_d, _rd, _total_e, _re, f"de_{m}", _locked_cnt[0], _locked_cnt[1], _pc[0], _pc[1])
        elif attr == "輪班DN":
            _rd, _rn = _r("dn_d","D"), _r("dn_n","N")
            print(f"[RATIO] {nurse_name} attr={attr} D:N = {_rd}:{_rn}")
            _add_pair_penalty(_total_d, _rd, _total_nv, _rn, f"dn_{m}", _locked_cnt[0], _locked_cnt[2], _pc[0], _pc[2])
        elif attr == "輪班EN":
            _re, _rn = _r("en_e","E"), _r("en_n","N")
            print(f"[RATIO] {nurse_name} attr={attr} E:N = {_re}:{_rn}")
            _add_pair_penalty(_total_e, _re, _total_nv, _rn, f"en_{m}", _locked_cnt[1], _locked_cnt[2], _pc[1], _pc[2])
        elif attr == "輪班DEN":
            _rd, _re, _rn = _r("den_d","D"), _r("den_e","E"), _r("den_n","N")
            print(f"[RATIO] {nurse_name} attr={attr} D:E:N = {_rd}:{_re}:{_rn}")
            _add_pair_penalty(_total_d, _rd, _total_e, _re, f"de_{m}", _locked_cnt[0], _locked_cnt[1], _pc[0], _pc[1])
            _add_pair_penalty(_total_d, _rd, _total_nv, _rn, f"dn_{m}", _locked_cnt[0], _locked_cnt[2], _pc[0], _pc[2])
        else:
            pass  # 固定班由 FIX_PENALTY 處理

        # ── 軟規則：孤立上班日懲罰（OFF-上班-OFF，出來上一天班很累）
        # 半職因工作天少、密度稀,solver 常把他們排成孤立日；用倍率加重讓 solver 優先讓半職連上
        # 跨月邊界處理:
        #   • t=0(本月第 1 天):讀 hist_si[m][-1](上月最後一天)。若上月最後一天是 OFF,
        #     且本月第 1 天上班、本月第 2 天 OFF → 才算孤立日。上月最後一天若上班,本月第 1
        #     天上班是「連 2 天上班」,不算孤立日。
        #   • t=n-1(本月最後一天):下月尚未排,無法判定。保守放過,不計入懲罰。
        ISOLATED_WORK_PENALTY = pen("ISOLATED_WORK_PENALTY", 750)
        _iso_ht_mult = pen_float("HT_ISOLATED_MULT", 2.5)
        _iso_pen_m = int(ISOLATED_WORK_PENALTY * _iso_ht_mult) if is_ht else ISOLATED_WORK_PENALTY
        _iso_vars_m: list = []
        # t=0:用上月最後一天 (hist_si[m][-1]) 判;3 = OFF-equivalent
        _prev_last_off = (m in hist_si) and (hist_si[m][-1] == 3)
        if _prev_last_off and n >= 2:
            iso0 = model.new_bool_var(f"isowork_{m}_0")
            work_0 = sum(b[m][0][s] for s in range(3))
            # 前一天(上月末)已是 OFF → iso0 = 1 若 當天上班 + 後一天 OFF
            model.add(iso0 >= work_0 + b[m][1][3] - 1)
            penalties.append(iso0 * _iso_pen_m)
            _all_iso_vars.append(iso0)
            _iso_vars_m.append(iso0)
        # 離職者:只掃 eff_days 內(避免離職日後的鎖 OFF 造成「最後上班日前一天」被誤判孤立)
        _iso_t_upper = (dep_info.get(uid, {}).get("eff_days") or n) - 1 if uid in dep_info else n - 1
        for t in range(1, _iso_t_upper):
            iso = model.new_bool_var(f"isowork_{m}_{t}")
            work_t = sum(b[m][t][s] for s in range(3))
            # iso = 1 若 前一天OFF + 當天上班 + 後一天OFF
            model.add(iso >= b[m][t-1][3] + work_t + b[m][t+1][3] - 2)
            penalties.append(iso * _iso_pen_m)
            _all_iso_vars.append(iso)
            _iso_vars_m.append(iso)
        # 每人孤立日硬上限(H17):全職 default 2,半職 default 1(密度稀,給 1 個 buffer)
        # -1 = 不限制;0 = 完全禁止(≤0);N>0 = 上限 N
        # 離職者:沿用一般邏輯(全職 2 / 半職 1),搭配 TERM_LAST_DAY 硬規則禁 E/N
        _is_dep_here = uid in dep_info
        _iso_per_cap = pen("ISO_MAX_PER_NURSE_HT", 1) if is_ht else pen("ISO_MAX_PER_NURSE", 2)
        # 優化 #16:當孤立日可能出現數 ≤ 上限,約束恆成立 → 跳過避免污染 unsat core
        if _iso_per_cap >= 0 and _iso_vars_m and len(_iso_vars_m) > _iso_per_cap and "iso_per" not in DEBUG_SKIP:
            _a_iso_m = model.new_bool_var(f"a_iso_per_{m}")
            model.add(sum(_iso_vars_m) <= _iso_per_cap).only_enforce_if(_a_iso_m)
            _tag = "離職者" if _is_dep_here else ("半職" if is_ht else "全職")
            _lbl = "禁止" if _iso_per_cap == 0 else f"≤ {_iso_per_cap}"
            assume_reg.append((_a_iso_m, f"{_tag}孤立日 {_lbl} — {nurse_name}"))

        # 塊狀懲罰/獎勵:短塊(1-2 天)罰、長塊(≥5 天)罰、中塊(3-4 天)獎勵
        # 「塊」= 同種上班班連續天數;遇 OFF/半/V/員/喪/延休/補休/調移 就斷開(已 lock 到 si=3)
        # 半職除外(工作天數少,塊本來就短)
        # Bug 1 修正(2026-12):SWITCH_MULT 只乘「反 switch」的 penalty(ULTRA/SHORT)。
        # LONG_BLOCK 和 MID_REWARD 不乘:
        #   - LONG × 2 會逼 solver 把長塊切開 → 反而更多 switch(與順班目標衝突)
        #   - MID_REWARD × 2 會誘 solver 多切成 3-4 天塊 → 也會製造更多 switch
        # 保留 ULTRA/SHORT × SWITCH_MULT 是因為避免 1-2 天塊和「順班」目標一致。
        _short2_pen = int(pen("SHORT_BLOCK_PENALTY", 800) * SWITCH_MULT)   # 2 天塊(保留 MULT)
        _ultra_pen  = int(pen("ULTRA_SHORT_BLOCK_PENALTY", 3000) * SWITCH_MULT)  # 1 天塊(保留 MULT)
        _long_pen = pen("LONG_BLOCK_PENALTY", 800)                        # 5+天長塊(不乘 MULT)
        _mid_reward = pen("MID_BLOCK_REWARD", 1500)                       # 3-4 天塊獎勵(不乘 MULT)
        if (_short2_pen > 0 or _ultra_pen > 0 or _long_pen > 0 or _mid_reward > 0) and not is_ht:
            for _s in (0, 1, 2):  # 對 D/E/N 各自算塊
                for t in range(n):
                    # 超短塊 len=1: b[t][s]=1 且 前/後都不是 s(或邊界)
                    if _ultra_pen > 0:
                        _len1 = model.new_bool_var(f"blk1_{m}_{_s}_{t}")
                        _terms1 = [b[m][t][_s]]
                        if t > 0: _terms1.append(1 - b[m][t-1][_s])
                        if t < n - 1: _terms1.append(1 - b[m][t+1][_s])
                        model.add(_len1 >= sum(_terms1) - (len(_terms1) - 1))
                        for _tm in _terms1:
                            model.add(_len1 <= _tm)
                        penalties.append(_len1 * _ultra_pen)

                    # 短塊 len=2: b[t][s]=b[t+1][s]=1 且 前/後都不是 s
                    if _short2_pen > 0 and t <= n - 2:
                        _len2 = model.new_bool_var(f"blk2_{m}_{_s}_{t}")
                        _terms2 = [b[m][t][_s], b[m][t+1][_s]]
                        if t > 0: _terms2.append(1 - b[m][t-1][_s])
                        if t + 1 < n - 1: _terms2.append(1 - b[m][t+2][_s])
                        model.add(_len2 >= sum(_terms2) - (len(_terms2) - 1))
                        for _tm in _terms2:
                            model.add(_len2 <= _tm)
                        penalties.append(_len2 * _short2_pen)

                    # 中塊 len=3(甜蜜區獎勵):b[t..t+2][s]=1 且 前/後都不是 s
                    if _mid_reward > 0 and t <= n - 3:
                        _len3 = model.new_bool_var(f"blk3_{m}_{_s}_{t}")
                        _terms3 = [b[m][t+k][_s] for k in range(3)]
                        if t > 0: _terms3.append(1 - b[m][t-1][_s])
                        if t + 2 < n - 1: _terms3.append(1 - b[m][t+3][_s])
                        model.add(_len3 >= sum(_terms3) - (len(_terms3) - 1))
                        for _tm in _terms3:
                            model.add(_len3 <= _tm)
                        penalties.append(_len3 * (-_mid_reward))

                    # 中塊 len=4(甜蜜區獎勵):b[t..t+3][s]=1 且 前/後都不是 s
                    if _mid_reward > 0 and t <= n - 4:
                        _len4 = model.new_bool_var(f"blk4_{m}_{_s}_{t}")
                        _terms4 = [b[m][t+k][_s] for k in range(4)]
                        if t > 0: _terms4.append(1 - b[m][t-1][_s])
                        if t + 3 < n - 1: _terms4.append(1 - b[m][t+4][_s])
                        model.add(_len4 >= sum(_terms4) - (len(_terms4) - 1))
                        for _tm in _terms4:
                            model.add(_len4 <= _tm)
                        penalties.append(_len4 * (-_mid_reward))

                    # 長塊 ≥5: b[t..t+4][s]=1 且 t-1 不是 s(僅捕捉 run 起點)
                    if _long_pen > 0 and t <= n - 5:
                        _len5 = model.new_bool_var(f"blk5_{m}_{_s}_{t}")
                        _terms5 = [b[m][t+k][_s] for k in range(5)]
                        if t > 0: _terms5.append(1 - b[m][t-1][_s])
                        model.add(_len5 >= sum(_terms5) - (len(_terms5) - 1))
                        for _tm in _terms5:
                            model.add(_len5 <= _tm)
                        penalties.append(_len5 * _long_pen)

        # S11 班種段數集中:每人每種班 s(D/E/N),整週期的「段數」> 1 每多 1 段罰
        # 「段」定義:只看真正上班的工作日順序(OFF/半/V/員/喪/延休/補休/調移 全部穿透)
        # 例:D D OFF D D → 1 段 D;D E D → 2 段 D(E 打斷);D V V D → 1 段 D
        # 用「延續鏈」chain[t] = t 屬於某個 s 段的延續或起點
        # S11:seg_start_vars 一律建(硬上限需要),軟罰只在 _seg_pen>0 時 append
        _seg_pen = int(pen("SEGMENT_PENALTY", 5000) * SWITCH_MULT)
        _all_seg_starts_this_m: list = []
        # 優化 #10:固定班只上一種班,段數固定為 1,整段 chain/seg_start 建模無意義
        # 改在 for 迴圈外跳過(原本只在 line 1338 硬上限檢查時跳,bool 已白建)
        # 每個固定班護理師省 ~246 個 bool + 數百條線性約束(n=28)
        if fixed_si is None:
            for _s in (0, 1, 2):
                # chain[t] = b[t][s] OR (chain[t-1] AND b[t][3])
                chain = []
                for t in range(n):
                    ch = model.new_bool_var(f"chain_{m}_{_s}_{t}")
                    if t == 0:
                        model.add(ch == b[m][0][_s])
                    else:
                        cont = model.new_bool_var(f"cont_{m}_{_s}_{t}")
                        model.add(cont <= chain[t-1])
                        model.add(cont <= b[m][t][3])
                        model.add(cont >= chain[t-1] + b[m][t][3] - 1)
                        model.add(ch >= b[m][t][_s])
                        model.add(ch >= cont)
                        model.add(ch <= b[m][t][_s] + cont)
                    chain.append(ch)

                # seg_start[t] = b[t][s]=1 AND (t=0 OR chain[t-1]=0)
                seg_start_vars: list = []
                seg_start_vars.append(b[m][0][_s])  # t=0
                for t in range(1, n):
                    st = model.new_bool_var(f"segstart_{m}_{_s}_{t}")
                    model.add(st <= b[m][t][_s])
                    model.add(st <= 1 - chain[t-1])
                    model.add(st >= b[m][t][_s] - chain[t-1])
                    seg_start_vars.append(st)

                # 軟罰:段數超過 1 每多罰 SEGMENT_PENALTY(_seg_pen=0 時 skip)
                if _seg_pen > 0:
                    _seg_over = model.new_int_var(0, n, f"seg_over_{m}_{_s}")
                    model.add(_seg_over >= sum(seg_start_vars) - 1)
                    penalties.append(_seg_over * _seg_pen)

                # 累加本人所有班種的 seg_start(供 S11 硬上限用,一律收集)
                _all_seg_starts_this_m.extend(seg_start_vars)

        # ── S11 硬上限:每人整週期「所有班種段數加總」上限(2026-08-24 加,可調)
        # 進階調參可調 SEG_HARD_CAP_2(輪班2種)、SEG_HARD_CAP_3(輪班DEN);設 0 = 關閉此硬規則
        _is_ht_here = bool(nurses[m].get("halftime"))
        _nurse_name_here = nurses[m].get("name") or nurses[m]["uid"]   # 本地重取,避免用其他 loop 殘留
        if _all_seg_starts_this_m and not _is_ht_here and fixed_si is None:
            _allowed = SHIFT_ALLOWED.get(attr, ["D","E","N"])
            _seg_hard_cap = pen("SEG_HARD_CAP_3", 6) if len(_allowed) >= 3 else pen("SEG_HARD_CAP_2", 5)
            # 離職者:完全跳過 S11(樣本數小,段數比例縮容易過嚴反而 INFEASIBLE)
            _dep_here = dep_info.get(nurses[m]["uid"])
            if _dep_here:
                print(f"[S11] {_nurse_name_here} 離職者,跳過段數上限(eff_days={_dep_here['eff_days']}/{n})")
            elif _seg_hard_cap > 0 and "seg_hard" not in DEBUG_SKIP:   # 0 = 關掉硬規則
                _a_seg = model.new_bool_var(f"a_seg_hard_{m}")
                model.add(sum(_all_seg_starts_this_m) <= _seg_hard_cap).only_enforce_if(_a_seg)
                assume_reg.append((_a_seg, f"{attr}班種段數加總 ≤ {_seg_hard_cap} — {_nurse_name_here}"))

        if fixed_si is not None:
            # 固定班：偏離固定班種每格罰 FIX_PENALTY；並硬性限制偏離格數上限（fair版=0，其他版=2）
            deviation_terms = []
            for t in range(n):
                if t not in la_set:
                    for s in range(3):
                        if s != fixed_si:
                            penalties.append(b[m][t][s] * FIX_PENALTY)
                            deviation_terms.append(b[m][t][s])
            if deviation_terms:
                # 硬上限：偏離格數 ≤ FIX_MAX_DEVIATION;預填鎖定已超過時放寬
                locked_dev = sum(_locked_cnt[s] for s in range(3) if s != fixed_si)
                _fix_cap = max(FIX_MAX_DEVIATION, locked_dev)
                _a_fix = model.new_bool_var(f"a_fix_{m}")
                model.add(sum(deviation_terms) <= _fix_cap).only_enforce_if(_a_fix)
                assume_reg.append((_a_fix, f"{attr}固定班別(偏離≤{_fix_cap}格) — {nurse_name}"))
        else:
            # 軟規則 S8：順班。輪班本來就必須換班（2種班最少1次、3種班最少2次），
            # 這些「必要換班」不罰；只罰「多餘換班（超過必要數）」＋「沒休就換」加扣。
            allowed = SHIFT_ALLOWED.get(attr, WORK_SHIFTS)
            num_types = len([c for c in allowed if c in WORK_SHIFTS])
            if num_types <= 1:
                continue
            min_sw = num_types - 1               # 必要換班數（2種班=1、DEN=2、固定班=0）
            max_gap = weekly_max_off_total       # Rule7 限制最大連續 OFF
            E = int(pen("EXCESS_SWITCH_PENALTY", 1500) * SWITCH_MULT)   # 多餘換班扣分（超過必要數的每次）
            R = int(pen("DIRECT_SWITCH_PENALTY", 5000) * SWITCH_MULT)   # 沒休就換加扣（直接切換，必要或多餘皆計）

            all_sw_vars = []      # 每一次換班（含直接與隔OFF）
            direct_sw_vars = []   # 直接沒休就換（g=0）
            reverse_sw_vars = []  # 反向班換班：E→D、N→E、N→D（不論隔幾天 OFF/LA）
            REVERSE_PAIRS = {(1, 0), (2, 1), (2, 0)}  # (s1, s2) SI 對應 D=0/E=1/N=2
            # 班型轉換偵測（統一時間軸：history 併入，不特判第一天）
            for t in range(n):
                for s2 in range(3):
                    if WORK_SHIFTS[s2] not in allowed:
                        continue
                    max_g = min(max_gap, t + HISTORY_DAYS - 1)
                    for g in range(max_g + 1):  # g = 中間連續 OFF 天數
                        t1 = t - g - 1
                        if t1 < -HISTORY_DAYS:
                            continue
                        for s1 in range(3):
                            if s1 == s2:
                                continue
                            if WORK_SHIFTS[s1] not in allowed:
                                continue
                            parts = ([bx(m, t1, s1)]
                                     + [bx(m, t1 + k, 3) for k in range(1, g + 1)]
                                     + [bx(m, t, s2)])
                            const_sum = sum(p for p in parts if isinstance(p, int))
                            var_parts = [p for p in parts if not isinstance(p, int)]
                            sw = model.new_bool_var(f"gsw_{m}_{t}_{g}_{s1}_{s2}")
                            model.add(sw >= sum(var_parts) + const_sum - (g + 1))
                            all_sw_vars.append(sw)
                            if g == 0:
                                direct_sw_vars.append(sw)
                            if (s1, s2) in REVERSE_PAIRS:
                                reverse_sw_vars.append(sw)
            if all_sw_vars:
                # 多餘換班 = max(0, 總換班 − 必要換班數)，每次扣 E
                excess = model.new_int_var(0, n, f"excess_sw_{m}")
                model.add(excess >= sum(all_sw_vars) - min_sw)
                penalties.append(excess * E)
                # 沒休就換：每次直接切換另加扣 R（必要或多餘皆計）
                if direct_sw_vars:
                    penalties.append(sum(direct_sw_vars) * R)
                    _all_dsw_vars.extend(direct_sw_vars)
                    # 硬上限：每人全週期「沒休就換」次數 ≤ DIRECT_SWITCH_HARD_CAP
                    # 語意對齊 ISO_MAX_PER_NURSE 等：-1=不限制；0=完全禁止；N>0=上限 N。
                    # 2026-12-18 用戶要求:離職者也要遵守(不再跳過)
                    _dsw_hard_cap = pen("DIRECT_SWITCH_HARD_CAP", 1)
                    _nurse_name_dsw = nurses[m].get("name") or nurses[m].get("uid")  # 用當前 m 的真實名字(避免 stale nurse_name)
                    if _dsw_hard_cap >= 0:
                        _a_dsw = model.new_bool_var(f"a_dsw_hard_{m}")
                        model.add(sum(direct_sw_vars) <= _dsw_hard_cap).only_enforce_if(_a_dsw)
                        _lbl_dsw = "禁止任何沒休就換" if _dsw_hard_cap == 0 else f"沒休就換次數 ≤ {_dsw_hard_cap}"
                        assume_reg.append((_a_dsw, f"{_lbl_dsw} — {_nurse_name_dsw}"))
                # 反向班換班額外罰(硬規則已擋未隔 OFF,此為合法反向的軟罰)
                _rev_pen = int(pen("REVERSE_SWITCH_PENALTY", 450) * SWITCH_MULT)
                if _rev_pen > 0 and reverse_sw_vars:
                    penalties.append(sum(reverse_sw_vars) * _rev_pen)
                # [TEST] 每人換班次數硬上限(env SW_MAX_PER_NURSE_DEN / SW_MAX_PER_NURSE_2 啟用)
                _sw_cap_den = int(os.getenv("SW_MAX_PER_NURSE_DEN", "0") or "0")
                _sw_cap_2 = int(os.getenv("SW_MAX_PER_NURSE_2", "0") or "0")
                _sw_cap = _sw_cap_den if num_types >= 3 else _sw_cap_2
                if _sw_cap > 0:
                    _a_sw_m = model.new_bool_var(f"a_sw_per_{m}")
                    model.add(sum(all_sw_vars) <= _sw_cap).only_enforce_if(_a_sw_m)
                    assume_reg.append((_a_sw_m, f"每人換班次數 ≤ {_sw_cap} — {nurse_name}"))

    # ── 孤立日總數硬上限: -1 = 不限制(預設);0 = 完全禁止(≤0);N>0 = 上限 N
    # 歷史預設為 0,但與 ISO_MAX_PER_NURSE(預設 2)邏輯衝突 — 改為 -1 讓 per-nurse H18 當真正把關
    _ISO_TOTAL_MAX = pen("ISOLATED_MAX_TOTAL", -1)
    if _ISO_TOTAL_MAX >= 0 and _all_iso_vars and "iso_total" not in DEBUG_SKIP:
        _lbl = "禁止任何孤立日" if _ISO_TOTAL_MAX == 0 else f"全體孤立日總數 ≤ {_ISO_TOTAL_MAX}"
        _a_iso_total = model.new_bool_var("a_iso_total")
        model.add(sum(_all_iso_vars) <= _ISO_TOTAL_MAX).only_enforce_if(_a_iso_total)
        assume_reg.append((_a_iso_total, f"孤立日總數上限(全體 ≤ {_ISO_TOTAL_MAX})"))
        print(f"[ISO_LIMIT] 加硬上限:{_lbl}")

    # ── H28 沒休就換總數硬上限(全體合計):-1 = 不限制;0 = 完全禁止;N>0 = 全單位合計 ≤ N 次(預設 0)
    #    與 H21 每人上限並存,較嚴者生效
    _DSW_TOTAL_MAX = pen("DIRECT_SWITCH_TOTAL_CAP", 0)
    if _DSW_TOTAL_MAX >= 0 and _all_dsw_vars and "dsw_total" not in DEBUG_SKIP:
        _a_dsw_total = model.new_bool_var("a_dsw_total")
        model.add(sum(_all_dsw_vars) <= _DSW_TOTAL_MAX).only_enforce_if(_a_dsw_total)
        assume_reg.append((_a_dsw_total, "禁止任何沒休就換(全體總數)" if _DSW_TOTAL_MAX == 0
                           else f"沒休就換總數上限(全體 ≤ {_DSW_TOTAL_MAX} 次)"))
        print(f"[DSW_TOTAL] 加硬上限:全體沒休就換 ≤ {_DSW_TOTAL_MAX}")

    model.minimize(sum(penalties))

    # ── 求解前診斷
    print(f"\n[SOLVE] 護理師={M} 週期={n}天 需求D/E/N={daily_d}/{daily_e}/{daily_n}")
    _M_clin = M - len(trainee_set)   # 臨床人數（不含新人）
    print(f"[SOLVE] 總工作需求={total_work_demand}  臨床可提供={sum((n - (part_off if nurses[m].get('halftime') else full_off)) for m in range(M) if m not in trainee_set)}  (M={M} 含 {len(trainee_set)} 新人)")
    print(f"[SOLVE] 反向班={no_reverse} 一例一休={one_in_seven} 連班上限={max_consec} full_off={full_off} part_off={part_off}")
    print(f"[SOLVE] 變數數={model.proto.variables.__len__()}  約束數={len(model.proto.constraints)}")
    # 各班可排護理師數
    # 各班可排「臨床」人數（不含新人；新人不佔臨床人力名額）
    cap_d = sum(1 for m in range(M) if m not in trainee_set and 0 in {SI.get(s) for s in SHIFT_ALLOWED.get(nurses[m].get("attr","輪班DEN"), WORK_SHIFTS)})
    cap_e = sum(1 for m in range(M) if m not in trainee_set and 1 in {SI.get(s) for s in SHIFT_ALLOWED.get(nurses[m].get("attr","輪班DEN"), WORK_SHIFTS)})
    cap_n = sum(1 for m in range(M) if m not in trainee_set and 2 in {SI.get(s) for s in SHIFT_ALLOWED.get(nurses[m].get("attr","輪班DEN"), WORK_SHIFTS)})
    print(f"[SOLVE] 可排D班護理師={cap_d}人（需求{daily_d}）可排E班={cap_e}人（需求{daily_e}）可排N班={cap_n}人（需求{daily_n}）")
    for m in range(M):
        attr = nurses[m].get("attr","?")
        ht = nurses[m].get("halftime", False)
        allowed = SHIFT_ALLOWED.get(attr, WORK_SHIFTS)
        fixed = FIXED_SHIFT_MAP.get(attr)
        print(f"[NURSE] {nurses[m].get('name','?')} attr={attr} halftime={ht} allowed={list(allowed)} fixed={fixed}")

    # ── 預先衝突診斷（結果回傳給前端）
    pre_conflicts: list[str] = []

    # 診斷 1(已合併到預填鎖定階段,line ~1094-1106,避免重複訊息;此處保留註解不做事)

    # 診斷 2：確認班人數 > 當日需求（新人不計入臨床人數，故不算入此檢查）
    locked_by_day: dict[int, dict[int, int]] = {}
    for m in range(M):
        if m in trainee_set:
            continue
        uid = nurses[m]["uid"]
        for t, d_str in enumerate(cycle_dates):
            key = (uid, d_str)
            if key not in existing:
                continue
            row = existing[key]
            shift = row.get("shift") or "OFF"
            if not row.get("confirmed"):
                continue
            si = SI.get(shift)
            if si is None or si == 3:
                continue
            locked_by_day.setdefault(t, {0:0, 1:0, 2:0})[si] += 1
    for t, counts in locked_by_day.items():
        for si, req, sname in [(0, day_d[t], "D"), (1, day_e[t], "E"), (2, day_n[t], "N")]:
            if counts[si] > req:
                msg = f"【人數超標】{cycle_dates[t]} {sname}班已確認 {counts[si]} 人，超過需求 {req} 人"
                pre_conflicts.append(msg)
                print(f"[CONFLICT] {msg}")

    # 診斷 3：同一週已鎖定（含未確認之預填）班種超過 2 種 → 與「每週至多兩種班別」硬規則
    # 恆無法並存的真衝突（此規則不放寬，須靠人工調整預填資料）
    for m in range(M):
        uid = nurses[m]["uid"]
        name = nurses[m].get("name") or uid
        attr_m = nurses[m].get("attr", "輪班DEN")
        if attr_m == "輪班DEN":
            continue  # DEN 本身允許三種班，不受此限
        for ws, we in weeks:
            week_si: dict[int, list[str]] = {}
            for t in range(ws, we + 1):
                d_str = cycle_dates[t]
                row = existing.get((uid, d_str))
                if not row or not row.get("shift"):
                    continue
                si = SI.get(row["shift"])
                if si is None or si == 3:
                    continue
                week_si.setdefault(si, []).append(d_str)
            if len(week_si) > 2:
                detail_days = "、".join(f"{d}={['D','E','N'][si]}" for si, ds in week_si.items() for d in ds)
                msg = f"【每週超過兩種班】{name}（{attr_m}）{cycle_dates[ws]}~{cycle_dates[we]} 已有 {len(week_si)} 種班別預填：{detail_days}，違反「每週至多兩種班別」硬規則，請調整其中一格"
                pre_conflicts.append(msg)
                print(f"[CONFLICT] {msg}")

    # 診斷 4：反向班預填衝突（E→D、N→E、N→D 沒隔開,不管確認或未確認）
    if no_reverse:
        # 用 shift 字串比 shift index 更保險（要考慮已鎖 shift 之類）
        for m in range(M):
            uid = nurses[m]["uid"]
            name = nurses[m].get("name") or uid
            # 取每人的 t → shift 映射（限本次週期天）
            def _get_shift(_t):
                if _t < 0 or _t >= n:
                    return None
                r = existing.get((uid, cycle_dates[_t]))
                return (r.get("shift") if r else None) or None
            for t in range(n - 1):
                sh_t   = _get_shift(t)
                sh_t1  = _get_shift(t + 1)
                if not sh_t or not sh_t1:
                    continue
                # E→D、N→E 需隔 1 天休
                if sh_t == "E" and sh_t1 == "D":
                    msg = f"【反向班預填】{name} {cycle_dates[t]}(E)→{cycle_dates[t+1]}(D) 之間應隔 1 天 OFF；請把其中一格改為 OFF 或不同班"
                    pre_conflicts.append(msg); print(f"[CONFLICT] {msg}")
                if sh_t == "N" and sh_t1 == "E":
                    msg = f"【反向班預填】{name} {cycle_dates[t]}(N)→{cycle_dates[t+1]}(E) 之間應隔 1 天 OFF"
                    pre_conflicts.append(msg); print(f"[CONFLICT] {msg}")
                # N→D 需隔 2 天 OFF：檢查 t+1 是否 D，或 t+2 是否 D
                if sh_t == "N":
                    if sh_t1 == "D":
                        msg = f"【反向班預填】{name} {cycle_dates[t]}(N)→{cycle_dates[t+1]}(D) 之間應隔 2 天 OFF"
                        pre_conflicts.append(msg); print(f"[CONFLICT] {msg}")
                    sh_t2 = _get_shift(t + 2)
                    if sh_t2 == "D":
                        msg = f"【反向班預填】{name} {cycle_dates[t]}(N)→{cycle_dates[t+2]}(D) 之間應隔 2 天 OFF（目前只隔 1 天）"
                        pre_conflicts.append(msg); print(f"[CONFLICT] {msg}")

    # 診斷 5:連續上班預填超標(只掃本次週期內,不含歷史)
    # LA(V/員/喪/病⋯)一律算入連續
    _include_la_diag = True   # 2026-12-24:固定計入(只有 OFF/半 能中斷連續出勤)
    if max_consec > 0 and "consec_diag" not in DEBUG_SKIP:
        if _include_la_diag:
            REST_SET = REST_CODES | {"OFF"}
            LABEL = "連續上班類+LA 超標"
        else:
            REST_SET = REST_CODES | LEAVE_ADJUST | {"OFF"}
            LABEL = "連續上班超標"
        for m in range(M):
            uid = nurses[m]["uid"]
            name = nurses[m].get("name") or uid
            run = 0
            run_start_label = None
            reported = False
            for t in range(n):
                r = existing.get((uid, cycle_dates[t]))
                sh = (r.get("shift") if r else None)
                if not sh:
                    run = 0; run_start_label = None
                    continue
                if sh in REST_SET:
                    run = 0; run_start_label = None
                else:
                    if run == 0:
                        run_start_label = cycle_dates[t]
                    run += 1
                    if run > max_consec and not reported:
                        msg = f"【{LABEL}】{name} 從 {run_start_label} 起已預填 {run} 天,超過上限 {max_consec} 天"
                        pre_conflicts.append(msg); print(f"[CONFLICT] {msg}")
                        reported = True

    # 診斷 6：一例一休(勾選時)——某週已鎖上班天數過多,剩不到 2 天可 OFF
    if one_in_seven:
        REST_LIKE = REST_CODES | LEAVE_ADJUST | {"OFF"}
        for m in range(M):
            if nurses[m].get("halftime"):
                continue  # 半職不套一例一休
            uid = nurses[m]["uid"]
            name = nurses[m].get("name") or uid
            for wi, (ws, we) in enumerate(weeks):
                week_len = we - ws + 1
                work_days = 0
                for t in range(ws, we + 1):
                    r = existing.get((uid, cycle_dates[t]))
                    sh = (r.get("shift") if r else None)
                    if sh and sh not in REST_LIKE:
                        work_days += 1
                if work_days > week_len - 2:
                    msg = f"【一例一休衝突】{name} 第{wi+1}週({cycle_dates[ws]}~{cycle_dates[we]}) 已預填 {work_days} 天上班,只剩 {week_len - work_days} 天可 OFF,不夠 2 天;請取消一格上班改為 OFF,或關閉「一例一休」硬規則"
                    pre_conflicts.append(msg); print(f"[CONFLICT] {msg}")

    # 診斷 7:H16 已鎖狀態下每人是否可能連 2 天 OFF/半(全職硬規則)
    # 找出被鎖為工作班的天,檢查是否存在任一對 (t, t+1) 兩天都可為 OFF
    # LEAVE_ADJUST 天不算入配對(與 H16 建模一致)
    if "two_off" not in DEBUG_SKIP:
        for m in range(M):
            if nurses[m].get("halftime"):
                continue  # 半職除外
            uid = nurses[m]["uid"]
            name = nurses[m].get("name") or uid
            la_days = leave_adjust_per_m.get(m, set())
            locked_work: set[int] = set()
            for t, d_str in enumerate(cycle_dates):
                r = existing.get((uid, d_str))
                if not r:
                    continue
                sh = r.get("shift")
                if not sh:
                    continue
                if r.get("confirmed", False) and overwrite_confirmed:
                    continue
                # 行政班(書/會/公)視同工作班;LEAVE_ADJUST 與 REST_CODES 不視為工作
                if sh in LEAVE_ADJUST or sh in REST_CODES or sh == "OFF":
                    continue
                if sh in ADMIN_SHIFTS or sh in SI:
                    locked_work.add(t)
            has_pair = False
            for t in range(n - 1):
                if t in la_days or (t + 1) in la_days:
                    continue
                if t in locked_work or (t + 1) in locked_work:
                    continue
                has_pair = True
                break
            if not has_pair:
                msg = f"【連續2天OFF】{name} 已預填/確認狀況下,週期內找不到任何連續 2 天可為 OFF/半 的位置;將違反 H16(全職每週期至少連續 2 天 OFF)"
                pre_conflicts.append(msg); print(f"[CONFLICT] {msg}")

    # ── 預先檢查(健檢與生成失敗共用):只看「預班 + 規則」就能判斷一定排不出來的狀況,
    #    用白話+數字說明原因。critical = 幾乎一定失敗;warning = 系統會讓路,但值得注意。
    def _run_prechecks():
        crit: list[str] = []
        warn: list[str] = []
        _wk = "一二三四五六日"
        def _md(t):
            d = cycle_dates[t]
            return f"{int(d[5:7])}/{int(d[8:10])}({_wk[weekdays[t]]})"
        def _nm(m):
            return nurses[m].get("name") or nurses[m]["uid"]
        _uid2m = {nurses[i]["uid"]: i for i in range(M)}
        OFF_LIKE = ("OFF", "LA", "TERM")

        # 每格狀態:None=空白 / D,E,N / ADMIN(行政班,視同 D 但不佔臨床人力) / OFF / LA(放假調整類) / TERM(離職後)
        cell: dict = {}
        raw: dict = {}
        for m in range(M):
            _u = nurses[m]["uid"]
            _dp = dep_info.get(_u)
            for t, d in enumerate(cycle_dates):
                if _dp and t >= _dp["eff_days"]:
                    cell[(m, t)] = "TERM"; continue
                r = existing.get((_u, d))
                sh = (r.get("shift") if r else None) or None
                raw[(m, t)] = sh
                if not sh:
                    cell[(m, t)] = None
                elif sh in ADMIN_SHIFTS:
                    cell[(m, t)] = "ADMIN"
                elif sh in LEAVE_ADJUST:
                    cell[(m, t)] = "LA"
                elif sh in REST_CODES or sh == "OFF":
                    cell[(m, t)] = "OFF"
                elif sh in ("D", "E", "N"):
                    cell[(m, t)] = sh
                else:
                    cell[(m, t)] = None

        # 班別限制(空白格才生效;預填優先)
        restr: dict = {}
        for r in _shift_restrictions_list:
            mm = _uid2m.get(r.get("nurse_uid"))
            s_, e_ = r.get("start_date"), r.get("end_date")
            al = {x for x in (r.get("allowed_shifts") or []) if x in ("D", "E", "N")}
            if mm is None or not s_ or not e_ or not al:
                continue
            for t, d in enumerate(cycle_dates):
                if not (s_ <= d <= e_):
                    continue
                restr[(mm, t)] = restr.get((mm, t), {"D", "E", "N"}) & al
                c = cell[(mm, t)]
                cw = "D" if c == "ADMIN" else c
                if cw in ("D", "E", "N") and cw not in al:
                    warn.append(f"【班別限制 vs 預班】{_nm(mm)} {_md(t)} 預填 {raw.get((mm, t))},但班別限制這段只能上 {'/'.join(sorted(al))};系統以預班為準")

        def poss(m, t, relax_fixed=False):
            """這格「可能」排成哪些班(含 OFF)"""
            c = cell[(m, t)]
            if c in OFF_LIKE:
                return {"OFF"}
            if c == "ADMIN":
                return {"D"}
            if c in ("D", "E", "N"):
                return {c}
            attr = nurses[m].get("attr") or "輪班DEN"
            if relax_fixed and attr in FIXED_SHIFT_MAP and FIX_MAX_DEVIATION > 0:
                al = {"D", "E", "N"}
            else:
                al = set(SHIFT_ALLOWED.get(attr, ["D", "E", "N"]))
            al &= restr.get((m, t), {"D", "E", "N"})
            al = al | {"OFF"}
            return al - set(avoid_of(m, t))

        def avoid_of(m, t):
            return (_avoid_map.get(nurses[m]["uid"]) or {}).get(cycle_dates[t]) or []

        for m in range(M):
            for t in range(n):
                av = avoid_of(m, t)
                if not av:
                    continue
                c = cell[(m, t)]
                if c == "TERM":
                    continue
                if c is None:
                    if not poss(m, t):
                        crit.append(f"【不要某班】{_nm(m)} {_md(t)} 不要{'、'.join(av)},扣掉輪班屬性/班別限制後這天沒有任何班可以排;請少選一個")
                else:
                    cw = {"ADMIN": "D", "LA": "OFF"}.get(c, c)
                    if cw in av:
                        warn.append(f"【不要某班 vs 預班】{_nm(m)} {_md(t)} 設了不要{'、'.join(av)},但已預填 {raw.get((m, t))};系統以預班為準")

        _slack = max(0, pen("SLACK_MAX_PER_NURSE", 0))
        def _off_need(m):
            _u = nurses[m]["uid"]
            la = sum(1 for t in range(n) if cell[(m, t)] == "LA")
            if _u in dep_info:
                return dep_info[_u]["min_off"], la, 0
            od = part_off if nurses[m].get("halftime") else full_off
            return max(0, min(od, n - la - 1)), la, _slack

        # 1. 班次比例硬上限
        _cap_days = pen("RATIO_CAP_DAYS", 5)
        _pairs = {"輪班DE": [("D", "E")], "輪班DN": [("D", "N")], "輪班EN": [("E", "N")],
                  "輪班DEN": [("D", "E"), ("D", "N")]}
        _kp = {"輪班DE": "de", "輪班DN": "dn", "輪班EN": "en", "輪班DEN": "den"}
        for m in range(M):
            _u = nurses[m]["uid"]
            attr = nurses[m].get("attr") or "輪班DEN"
            if _u in dep_info or attr not in _pairs:
                continue
            letters = [L for L in ("D", "E", "N") if L in SHIFT_ALLOWED[attr]]
            prs = _pairs[attr]
            ov = ratio_overrides.get(_u, {})
            def _rv(L, _ov=ov, _attr=attr):
                v = _ov.get(L)
                if v is None:
                    v = ratio.get(f"{_kp[_attr]}_{L.lower()}")
                return max(1, int(v) if v is not None else 1)
            rat = {L: _rv(L) for L in letters}
            lo = {L: 0 for L in ("D", "E", "N")}
            hi = {L: 0 for L in ("D", "E", "N")}
            forced_off = 0
            work_possible = 0
            for t in range(n):
                c = cell[(m, t)]
                if c == "OFF":
                    forced_off += 1
                p = poss(m, t)
                w = p - {"OFF"}
                if w:
                    work_possible += 1
                if len(p) == 1 and w:
                    lo[next(iter(w))] += 1
                for L in w:
                    hi[L] += 1
            od, la, sl = _off_need(m)
            w_max = min(work_possible, n - la - max(od - sl, forced_off))
            w_min = max(sum(lo.values()), w_max - 2)
            if w_max <= 0:
                continue

            def _margin(cnt, rt):
                mg = None
                for a, b2 in prs:
                    capv = max(_cap_days * (rt[a] + rt[b2]), abs(lo[a] * rt[b2] - lo[b2] * rt[a]))
                    dv = abs(cnt[a] * rt[b2] - cnt[b2] * rt[a])
                    x = (capv - dv) / (rt[a] + rt[b2])
                    mg = x if mg is None else min(mg, x)
                return mg

            def _best(rt):
                best = None
                for W in range(w_min, w_max + 1):
                    if len(letters) == 2:
                        a, b2 = letters
                        _extra = sum(lo[k] for k in ("D", "E", "N") if k not in letters)
                        for va in range(lo[a], hi[a] + 1):
                            vb = W - _extra - va
                            if lo[b2] <= vb <= hi[b2]:
                                mg = _margin({a: va, b2: vb, **{k: 0 for k in ("D", "E", "N") if k not in (a, b2)}}, rt)
                                best = mg if best is None else max(best, mg)
                    else:
                        for va in range(lo["D"], hi["D"] + 1):
                            for vb in range(lo["E"], hi["E"] + 1):
                                vc = W - va - vb
                                if lo["N"] <= vc <= hi["N"]:
                                    mg = _margin({"D": va, "E": vb, "N": vc}, rt)
                                    best = mg if best is None else max(best, mg)
                return best

            b0 = _best(rat)
            if b0 is not None and b0 >= 0:
                continue
            # 找一組可行、餘裕最大的個人比例當建議
            import itertools as _it
            sugg, sugg_mg = None, None
            for combo in _it.product(range(1, 5), repeat=len(letters)):
                if math.gcd(*combo) != 1:
                    continue
                rt = dict(zip(letters, combo))
                mg = _best(rt)
                if mg is not None and mg >= 0 and (sugg_mg is None or mg > sugg_mg):
                    sugg, sugg_mg = rt, mg
            rng = "、".join(f"{L} 可上 {lo[L]}~{hi[L]} 天" for L in letters)
            msg = (f"【班次比例】{_nm(m)}({attr})這期約要上 {w_min}~{w_max} 天班(以應休 {od} 天估算);"
                   f"依預班與班別限制,{rng}。"
                   f"但比例設定 {':'.join(letters)} = {':'.join(str(rat[L]) for L in letters)}"
                   f"(最多只能偏差約 {_cap_days} 天),怎麼分配都超過上限 → 排不出來。")
            if sugg:
                msg += (f"建議:到「排班規則 → 輪班比例設定 → 個別護理師比例覆蓋」給她設 "
                        f"{':'.join(letters)} = {':'.join(str(sugg[L]) for L in letters)},或調整她的班別限制/預班")
            else:
                msg += "建議:調整她的班別限制或預班(單靠改比例也排不進去)"
            crit.append(msg)

        # 2. 應休天數:預填上班太多,剩下的格子湊不到應休
        for m in range(M):
            od, la, sl = _off_need(m)
            locked_work = sum(1 for t in range(n) if cell[(m, t)] in ("D", "E", "N", "ADMIN"))
            room = sum(1 for t in range(n) if cell[(m, t)] not in ("D", "E", "N", "ADMIN", "LA", "TERM") and "OFF" in poss(m, t))
            need = od - sl
            if room < need:
                crit.append(f"【應休不足】{_nm(m)} 已預填上班 {locked_work} 天,剩下最多只能休 {room} 天,不夠應休 {need} 天;請把幾格上班改成空白或 OFF")
            _u = nurses[m]["uid"]
            if _u in _extra_off_uids and _u not in dep_info:
                _nd = max(1, min(3, int(_extra_off_days_by_uid.get(_u, pen("EXTRA_OFF_MIN_DAYS", 1)))))
                if room < od + _nd:
                    crit.append(f"【多餘 OFF 名單】{_nm(m)} 要多休 {_nd} 天(共 {od + _nd} 天),但預填上班後最多只能休 {room} 天;請減少她的預填上班,或把她移出「多餘 OFF 分配」名單")

        # 2b. 「多餘 OFF 不能多給」名單:預填的 OFF 已超過應休
        for m in range(M):
            if nurses[m]["uid"] not in _no_extra_off_uids:
                continue
            od, la, sl = _off_need(m)
            pre_off = sum(1 for t in range(n) if cell[(m, t)] == "OFF")
            if pre_off > od:
                crit.append(f"【多餘 OFF 不能多給】{_nm(m)} 在「不能多給」名單,應休 {od} 天,但已預填 OFF {pre_off} 天;請把多的 {pre_off - od} 天 OFF 改掉,或把她移出名單")

        # 3. 每日各班人數 / leader
        _clin = [m for m in range(M) if m not in trainee_set]
        for t in range(n):
            any_work = 0
            for m in _clin:
                if poss(m, t, True) - {"OFF"} and cell[(m, t)] != "ADMIN":
                    any_work += 1
            tot_req = day_d[t] + day_e[t] + day_n[t]
            if any_work < tot_req:
                crit.append(f"【人力不足】{_md(t)} 三班共需要 {tot_req} 人,但扣掉已預班休假/行政班後只剩 {any_work} 人能上班")
            for si, L, req in ((0, "D", day_d[t]), (1, "E", day_e[t]), (2, "N", day_n[t])):
                locked = [m for m in _clin if cell[(m, t)] == L]
                if len(locked) > req:
                    crit.append(f"【人數超標】{_md(t)} {L}班已預填 {len(locked)} 人({'、'.join(_nm(x) for x in locked)}),超過需求 {req} 人;請把其中 {len(locked) - req} 格改掉")
                    continue
                can = [m for m in _clin if cell[(m, t)] != "ADMIN" and L in poss(m, t, True)]
                if len(can) < req:
                    crit.append(f"【人力不足】{_md(t)} {L}班需要 {req} 人,但扣掉預班休假/其他班/班別限制/輪班屬性後只剩 {len(can)} 人能上")
                if req <= 0:
                    continue
                cl = [x for x in _capable_leaders[si] if _level_active_on_day(x, t)]
                if cl and not any(cell[(x, t)] != "ADMIN" and L in poss(x, t) for x in cl):
                    crit.append(f"【leader 不足】{_md(t)} {L}班需要至少 1 位 leader,但能上 {L} 的 leader({'、'.join(_nm(x) for x in cl)})這天都已預班休假或其他班")
                cs = [x for x in _capable_seconds[si] if _level_active_on_day(x, t)]
                if len(cs) >= 2:
                    tgt = min(2, req)
                    av = [x for x in cs if cell[(x, t)] != "ADMIN" and L in poss(x, t)]
                    if len(av) < tgt:
                        crit.append(f"【資深人力不足】{_md(t)} {L}班需要至少 {tgt} 位 leader/second,但這天只剩 {len(av)} 位能上 {L}")

        # 4. 孤立日(OFF-上班-OFF)已由預班固定,超過上限
        for m in range(M):
            is_ht_m = bool(nurses[m].get("halftime"))
            cap_iso = pen("ISO_MAX_PER_NURSE_HT", 1) if is_ht_m else pen("ISO_MAX_PER_NURSE", 2)
            if cap_iso < 0:
                continue
            _u = nurses[m]["uid"]
            upper = (dep_info[_u]["eff_days"] - 1) if _u in dep_info else n - 1
            hits = []
            def _isoff(tt):
                if tt < 0:
                    return m in hist_si and hist_si[m][-1] == 3
                return cell[(m, tt)] in OFF_LIKE
            for t in range(0, upper):
                if t == 0 and not (m in hist_si and hist_si[m][-1] == 3):
                    continue
                if cell[(m, t)] in ("D", "E", "N", "ADMIN") and _isoff(t - 1) and _isoff(t + 1):
                    hits.append(_md(t))
            if len(hits) > cap_iso:
                _lim = "不可以有" if cap_iso == 0 else f"最多 {cap_iso} 個"
                crit.append(f"【孤立日】{_nm(m)} 預班已排成「休-上班-休」{len(hits)} 處({'、'.join(hits)}),規則{_lim}孤立日;請調整其中的預班")

        # 5. 日期互斥
        _d2t = {d: t for t, d in enumerate(cycle_dates)}
        for f in _forbidden_date_pairs_list:
            ta = [_d2t[x] for x in (f.get("dates_a") or []) if x in _d2t]
            tb = [_d2t[x] for x in (f.get("dates_b") or []) if x in _d2t]
            if not ta or not tb:
                continue
            capf = (len(ta) + len(tb)) // 2
            lbl = f.get("label") or "日期互斥"
            tg = set(f.get("nurse_uids") or [])
            for m in range(M):
                if tg and nurses[m]["uid"] not in tg:
                    continue
                offs = [t for t in ta + tb if cell[(m, t)] in OFF_LIKE]
                if len(offs) > capf:
                    crit.append(f"【日期互斥】{_nm(m)}「{lbl}」兩組日期最多休 {capf} 天,但預班已休 {len(offs)} 天({'、'.join(_md(t) for t in sorted(offs))})")

        # 6. 離職者最後上班日禁 E/N
        for _u, _info in dep_info.items():
            mm = _uid2m.get(_u)
            tl = _info["term_date_idx"]
            if mm is not None and 0 <= tl < n and cell[(mm, tl)] in ("E", "N"):
                crit.append(f"【離職最後一天】{_nm(mm)} 最後上班日 {_md(tl)} 預填 {cell[(mm, tl)]},規則只能上 D 或休假")

        # 7. 王不見王(兩人都預填時系統以預班為準)
        for p in _forbidden_pairs_list:
            ma, mb = _uid2m.get(p.get("a_uid")), _uid2m.get(p.get("b_uid"))
            if ma is None or mb is None or ma == mb:
                continue
            ps = p.get("start_date") or cycle_dates[0]
            pe = p.get("end_date") or cycle_dates[-1]
            for t, d in enumerate(cycle_dates):
                if ps <= d <= pe and cell[(ma, t)] in ("D", "E", "N") and cell[(ma, t)] == cell[(mb, t)]:
                    warn.append(f"【王不見王】{_nm(ma)} 和 {_nm(mb)} {_md(t)} 都預填 {cell[(ma, t)]} 班;系統以預班為準")

        # 8. 連續 OFF 超過上限(預班既成事實,系統會自動放寬)
        for m in range(M):
            if nurses[m].get("halftime"):
                continue
            run = 0
            for t in range(n):
                if cell[(m, t)] == "OFF":
                    run += 1
                    if run == weekly_max_off_total + 1:
                        warn.append(f"【連續 OFF】{_nm(m)} 預班從 {_md(t - run + 1)} 起連休超過 {weekly_max_off_total} 天;系統會以預班為準自動放寬")
                else:
                    run = 0

        # 既有診斷(反向班/連續上班/每週兩種班/一例一休/連休 2 天)也一起帶出;人數超標由上方較完整版本取代
        for msg in pre_conflicts:
            if not msg.startswith("【人數超標】"):
                crit.append(msg)
        return {"critical": crit, "warning": warn}

    _precheck = _run_prechecks()
    if precheck:
        # ── 深度檢查:逐條檢查沒有紅色時,直接問求解器「所有硬規則能不能同時成立」(不管班表好不好看)。
        #   抓得到跨多人、多天的組合衝突(例:某人 OFF 用完被迫上班 + 白班資深名額 + 別人的休假上限)。
        if not _precheck.get("critical") and os.getenv("PRECHECK_DEEP") != "0":
            import time as _time_dc
            _t_dc = _time_dc.time()
            try:
                model.clear_objective()
            except AttributeError:
                model.minimize(0)
            try:
                model.clear_hints()
            except AttributeError:
                pass
            # 可點名的硬規則是「開關 + only_enforce_if」;一定要把開關全部打開,否則求解器會自己關掉衝突的規則
            if assume_reg:
                model.clear_assumptions()
                model.add_assumptions([lit for lit, _ in assume_reg])
            _dc_sec = pen_float("PRECHECK_DEEP_SECONDS", 30.0)
            _dc = cp_model.CpSolver()
            _dc.parameters.max_time_in_seconds = _dc_sec
            _dc.parameters.num_workers = 8
            _dc_st = _dc.solve(model)
            print(f"[PRECHECK-DEEP] status={_dc.status_name(_dc_st)} {_time_dc.time() - _t_dc:.1f}s", flush=True)
            _senior_explained = False
            if _dc_st == cp_model.INFEASIBLE:
                # ── 資深人力缺口:其他硬規則都不動,只把 H7/H8(leader、leader/second 人數)拿掉,看排不排得出來。
                #    排得出來 → 主因是資深人力不夠,直接給這張卡,不再列長串衝突清單。
                #    (不算「缺幾班」:要最佳化才算得準,Railway 核心少、時間內常算不準,反而誤導)
                _sen_lits = [(lit, lab) for lit, lab in assume_reg if "leader" in lab]
                if _sen_lits:
                    try:
                        model.clear_assumptions()
                        _other = [lit for lit, lab in assume_reg if "leader" not in lab]
                        if _other:
                            model.add_assumptions(_other)
                        _sg = cp_model.CpSolver()
                        _sg.parameters.max_time_in_seconds = pen_float("PRECHECK_SENIOR_SECONDS", 60.0)
                        _sg.parameters.num_workers = 8
                        _sg_st = _sg.solve(model)
                        print(f"[PRECHECK-SENIOR] status={_sg.status_name(_sg_st)} {_time_dc.time() - _t_dc:.1f}s", flush=True)
                        if _sg_st in (cp_model.FEASIBLE, cp_model.OPTIMAL):
                            _senior_explained = True
                            if os.getenv("PRECHECK_SENIOR_MEASURE") == "1":
                                # 本機除錯用:量「最少幾個班湊不到」(要多核心才算得準,正式站不開)
                                model.maximize(sum(lit for lit, _ in _sen_lits))
                                _sm = cp_model.CpSolver()
                                _sm.parameters.max_time_in_seconds = pen_float("PRECHECK_SENIOR_MEASURE_SECONDS", 180.0)
                                _sm.parameters.num_workers = 8
                                _sm_st = _sm.solve(model)
                                if _sm_st in (cp_model.FEASIBLE, cp_model.OPTIMAL):
                                    _miss = [lab for lit, lab in _sen_lits if not _sm.boolean_value(lit)]
                                    print(f"[SENIOR-MEASURE] status={_sm.status_name(_sm_st)} 缺 {len(_miss)} 班 "
                                          f"(下限 {max(0, len(_sen_lits) - int(_sm.best_objective_bound + 1e-6))})", flush=True)
                                    for _lab in _miss:
                                        print(f"[SENIOR-MEASURE]   {_lab}", flush=True)
                            _promo = [f"{nx['name']}({int(nx['level_effective_from'][5:7])}/{int(nx['level_effective_from'][8:10])} 起)"
                                      for nx in nurses
                                      if nx.get("level_effective_from") and nx["level_effective_from"] > cycle_dates[0]
                                      and nx.get("level") in ("leader", "second")]
                            _msg = ("【資深人力不足】只要放寬 leader/second 人數(H7 每班 1 位 leader、H8 每班 2 位 leader/second)就排得出來,"
                                    "代表主要卡在資深人力不夠。常見情況是好幾天加總起來不夠,單看每天的人數都夠。")
                            if _promo:
                                _msg += f"\n  • 升格日前不算資深:{'、'.join(_promo)};提前升格日是最直接的解法"
                            _msg += "\n  • 也可以減少資深人員在這段期間的休假,或把部分 OFF 移到別週"
                            _precheck["critical"].append(_msg)
                    except Exception as _sge:
                        print(f"[PRECHECK-SENIOR] 失敗: {_sge}")
            if _dc_st == cp_model.INFEASIBLE and not _senior_explained:
                _card = ""
                if os.getenv("EXPLAIN_DISABLED") != "1":
                    try:
                        _ex = generate_schedule(explain=1, body={}, current_user=current_user)
                        _card = _format_explain_card(_ex)
                    except Exception as _exe:
                        print(f"[PRECHECK-DEEP] 衝突分析失敗: {_exe}")
                if _card:
                    _lines = [l.strip() for l in _card.splitlines()
                              if l.strip().startswith("•")]
                    _precheck["critical"].append(
                        "【組合衝突】單看每一格都沒問題,但下面這些條件合起來無法同時成立,"
                        "改掉其中「任何一個」就能排出來:\n" + "\n".join("  " + l for l in _lines))
                else:
                    _precheck["critical"].append(
                        "【組合衝突】所有硬規則合起來無法同時成立(一定會生成失敗),"
                        "但這次沒能在時間內找出是哪幾條;請按一鍵生成,失敗訊息會列出原因")
            elif _dc_st not in (cp_model.FEASIBLE, cp_model.OPTIMAL, cp_model.INFEASIBLE):
                _precheck["warning"].append(
                    f"【深度檢查】{int(_dc_sec)} 秒內沒能確定所有硬規則能否同時成立"
                    "(不一定有問題,可直接試著生成)")
        return _precheck

    # 注意：prefill_conflicts 是警告（已由例外日機制處理），不列入 INFEASIBLE 原因

    # 掛上 assumption 開關（全部設為真＝硬規則生效；presolve 會化簡掉，正常求解幾乎無額外開銷）。
    # 一旦無解，可用 solver.sufficient_assumptions_for_infeasibility() 反查互相矛盾的規則。
    if assume_reg:
        model.add_assumptions([lit for lit, _ in assume_reg])

    # ── 診斷模式:不做最佳化,直接找「最小衝突集合」後回傳(由一般模式排不出來時呼叫)
    if explain:
        return _explain_minimal_core(model, assume_reg, budget=pen_float("EXPLAIN_SECONDS", 60.0))

    # 保留一份「乾淨」模型(只含全部硬規則),給 SA 微調後做總檢查用。
    # 之後的 local re-solve 會在 model 上加「固定非熱點格」的約束,不能拿來驗證。
    try:
        _model_pristine = model.clone()
    except Exception as _ce:
        _model_pristine = None
        print(f"[SA-GUARD] 模型 clone 失敗,SA 後總檢查停用: {_ce}")

    # ── 暖啟動：若 body 帶入上次結果，餵給 solver 當 hint（僅提示、不強制；被硬約束反駁時自動忽略）
    # 直接從 Python 呼叫時 body 可能是 FastAPI Body sentinel 物件,不是 dict → 安全判斷
    _hint_schedules = (body.get("hint_schedules") if isinstance(body, dict) else None) or {}
    if _hint_schedules and "hint" not in DEBUG_SKIP:
        _hint_count = 0
        for _mi, _nu in enumerate(nurses):
            _uid = _nu.get("uid")
            _hs = _hint_schedules.get(_uid) if _uid else None
            if not _hs:
                continue
            for _t in range(n):
                _sh = _hs.get(cycle_dates[_t])
                if not _sh:
                    continue
                if _sh in SI:                # D/E/N
                    _hv = SI[_sh]
                elif _sh in REST_CODES:      # OFF、半 等應休 → 3
                    _hv = 3
                else:
                    continue                  # 放假/調整類已由鎖定處理，不重複 hint
                model.add_hint(x[_mi][_t], _hv)
                _hint_count += 1
        print(f"[HINT] warm-start with {_hint_count} cell hints from previous result")

    def _build_solver(seed=None, workers=None):
        _s = cp_model.CpSolver()
        # 各 profile 可各自設 solve 時間(如 balanced 因走 fallback 較久,default 120s 避免 Railway 300s 超時)
        # 讀取優先序:profile 專屬 key > 通用 MAIN_SOLVE_SECONDS > profile-specific hardcoded default
        _prof_key = f"MAIN_SOLVE_SECONDS_{profile.upper()}"
        # 各 profile 預設 120s(fallback 一次 = 240s + diag 45 = 285s 剛好 fit Railway 300s)
        _prof_default = 120
        _prof_secs = pen_float(_prof_key, _prof_default)
        _s.parameters.max_time_in_seconds = _prof_secs if _prof_secs > 0 else pen_float("MAIN_SOLVE_SECONDS", 180)
        _s.parameters.num_workers = workers if workers else pen("MAIN_SOLVE_WORKERS", 4)
        _s.parameters.repair_hint = True
        _s.parameters.linearization_level = 2
        # 前端 checkbox「隨機探索」勾選 → CP-SAT 隨機化搜尋(捨棄智慧啟發式,適合都卡住時)
        if random_search:
            _s.parameters.randomize_search = True
        if seed is not None:
            _s.parameters.random_seed = seed
        _job_register(_s)
        return _s

    # seed 挑選邏輯:
    # 1. 前端傳的 seed > 0 → 用它當首選
    # 2. env CP_SAT_SEED > 0 → 用它
    # 3. balanced default → seed=12345(實測最佳,memory 記載)
    # 4. 其他 profile → 用 default seed(不指定)
    # Seed 池 per profile(實測最佳排序,順序=首選→fallback)
    _seed_pools = {
        "balanced": [12345, 42, 7, 137, 0],   # 平衡版:seed=12345 最佳
        "smooth":   [7, 42, 137, 0, 1000],    # 順班版:seed=7 最佳(2026-08-24 實驗)
        "fair":     [1, 12345, 42, 137, 1000],# 公平版:seed=1(等同 default) 最佳
    }
    _cp_seed = int(os.getenv("CP_SAT_SEED", "0") or "0")
    _pool = _seed_pools.get(profile, [1])

    _first_seed = None
    if seed > 0:
        _first_seed = seed
    elif _cp_seed > 0:
        _first_seed = _cp_seed
    else:
        _first_seed = _pool[0]

    _used_seed = _first_seed

    # ── 兩階段求解(two_phase=1 時啟用):先 stop-after-first-solution 找可行解 → 當 hint 餵給主 solver
    # 動機:原本單階段在硬約束多/預填密的場景會卡在搜尋可行解階段(UNKNOWN 120s)。
    # 兩階段把「找可行」和「找優化」切開,Phase 1 大幅降低 solver 剪枝負擔。
    # 失敗退回機制:Phase 1 若也找不到,直接進原有單階段邏輯(hint 沒設,等於沒影響)。
    _t_solve0 = _gtime.time()
    _budget = (float(solve_budget) if solve_budget and solve_budget > 0
               else pen_float("GEN_JOB_SOLVE_BUDGET", 480.0) if solve_budget and solve_budget < 0
               else pen_float("GEN_SOLVE_BUDGET", 200.0))
    _solve_deadline = _t_solve0 + _budget
    print(f"[SOLVE] 主機 {_cpu_info()}  求解預算={_budget:.0f}s", flush=True)
    if two_phase == 1:
        print(f"[TWO_PHASE] 啟用兩階段求解", flush=True)
        _p1_solver = cp_model.CpSolver()
        _p1_secs = pen_float("P1_SOLVE_SECONDS", 80.0)
        _p1_solver.parameters.max_time_in_seconds = _p1_secs
        _p1_solver.parameters.num_workers = pen("MAIN_SOLVE_WORKERS", 4)
        _p1_solver.parameters.stop_after_first_solution = True
        _p1_solver.parameters.random_seed = _first_seed
        print(f"[TWO_PHASE] Phase 1 尋找可行解(timeout={_p1_secs:.0f}s, seed={_first_seed})", flush=True)
        _p1_status = _p1_solver.solve(model)
        print(f"[TWO_PHASE] Phase 1 status={_p1_solver.status_name(_p1_status)}  wall={_p1_solver.wall_time:.1f}s", flush=True)
        if _p1_status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            # Phase 1 成功 → 把所有 b[m][t][s] 設為 hint,主 solver 以此為暖啟動
            _hint_cnt = 0
            for _m in range(M):
                for _t in range(n):
                    for _s in range(4):
                        try:
                            model.add_hint(b[_m][_t][_s], _p1_solver.value(b[_m][_t][_s]))
                            _hint_cnt += 1
                        except Exception:
                            pass
            print(f"[TWO_PHASE] Phase 2 以 {_hint_cnt} 個 hint 暖啟動主 solver", flush=True)
        elif _p1_status == cp_model.INFEASIBLE:
            # Phase 1 證明 INFEASIBLE → 立刻取 unsat core 定位到底哪條規則死結
            try:
                _assumption_bools = [a for a, _ in assume_reg]
                _core = _p1_solver.sufficient_assumptions_for_infeasibility() if hasattr(_p1_solver, "sufficient_assumptions_for_infeasibility") else []
                _core_set = set(_core)
                _culprits = [label for a, label in assume_reg if a.index in _core_set]
                if _culprits:
                    print(f"[TWO_PHASE] Phase 1 INFEASIBLE 兇手 ({len(_culprits)} 條):", flush=True)
                    for _c in _culprits[:20]:
                        print(f"  → {_c}", flush=True)
                    if len(_culprits) > 20:
                        print(f"  → (另有 {len(_culprits)-20} 條)", flush=True)
                else:
                    print(f"[TWO_PHASE] Phase 1 INFEASIBLE 但 unsat core 空(propagation 階段死結,規則無 assume var 包裝)", flush=True)
            except Exception as _e:
                print(f"[TWO_PHASE] 取 unsat core 失敗: {_e}", flush=True)
            print(f"[TWO_PHASE] Phase 1 INFEASIBLE → 退回單階段", flush=True)
        else:
            print(f"[TWO_PHASE] Phase 1 無可行解({_p1_solver.status_name(_p1_status)}) → 退回單階段", flush=True)

    _multi_seed_info = None
    _second_seed = next((s for s in _pool if s != _first_seed), None)
    if multi_seed == 1 and _second_seed is not None:
        # 兩個 seed 同時跑,CPU 對半(總時間不變,避開 Railway 300s 上限)
        # OR-Tools solve 會釋放 GIL,兩個 thread 真正平行
        from concurrent.futures import ThreadPoolExecutor
        _total_workers = pen("MAIN_SOLVE_WORKERS", 4)
        _half = max(1, _total_workers // 2)
        _seeds = [_first_seed, _second_seed]
        _solvers = [_build_solver(seed=_sd, workers=_half) for _sd in _seeds]
        print(f"[MULTI-SEED] profile={profile} 並跑 seeds={_seeds} workers={_half}x2"
              f"{' (random_search=ON)' if random_search else ''}", flush=True)
        with ThreadPoolExecutor(max_workers=2) as _ex:
            _statuses = list(_ex.map(lambda _sv: _sv.solve(model), _solvers))
        _ok = (cp_model.OPTIMAL, cp_model.FEASIBLE)
        _cands = []
        for _sd, _sv, _st in zip(_seeds, _solvers, _statuses):
            _ov = _sv.objective_value if _st in _ok else None
            print(f"[MULTI-SEED] seed={_sd} status={_sv.status_name(_st)} obj={_ov} wall={_sv.wall_time:.1f}s", flush=True)
            _cands.append((_sd, _sv, _st, _ov))
        _feasible = [c for c in _cands if c[3] is not None]
        _pick = min(_feasible, key=lambda c: c[3]) if _feasible else _cands[0]
        _used_seed, solver, status = _pick[0], _pick[1], _pick[2]
        _multi_seed_info = {
            "seeds": [{"seed": c[0], "status": c[1].status_name(c[2]), "objective": c[3]} for c in _cands],
            "picked_seed": _used_seed,
        }
        print(f"[MULTI-SEED] 採用 seed={_used_seed}", flush=True)
    else:
        solver = _build_solver(seed=_first_seed)
        print(f"[SOLVE] profile={profile} using seed={_first_seed}{' (random_search=ON)' if random_search else ''}")
        status = solver.solve(model)
        print(f"[SOLVE] status={solver.status_name(status)}  wall_time={solver.wall_time:.1f}s")

    _job_check_cancel()
    # ── 方法 1(2026-12-29):主解時限內沒找到 → 在預算內輪替「只求可行」短跑(每次換起點),
    #    找到後拿它當起點、用剩餘時間做有目標的最佳化。弱主機上能否找到解很看起點運氣,多試幾次較穩。
    _diag_preset = None
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE) and status != cp_model.INFEASIBLE:
        _feas_model = model.clone()
        try:
            _feas_model.clear_objective()
        except AttributeError:
            _feas_model.minimize(0)
        try:
            _feas_model.clear_hints()
        except AttributeError:
            pass
        _try_secs = pen_float("FEAS_TRY_SECONDS", 60.0)
        _feas_seeds = [s for s in _pool if s != _used_seed] + [101, 202, 303, 404, 505, 606, 707, 808]
        _k = 0
        _fs = _fst = None
        while _k < len(_feas_seeds) and _gtime.time() < _solve_deadline - 15:
            _job_check_cancel()
            _fs = cp_model.CpSolver()
            _fs.parameters.max_time_in_seconds = max(10.0, min(_try_secs, _solve_deadline - _gtime.time()))
            _fs.parameters.num_workers = pen("FEAS_TRY_WORKERS", 8)
            _fs.parameters.random_seed = _feas_seeds[_k]
            _job_register(_fs)
            _fst = _fs.solve(_feas_model)
            print(f"[FEAS-TRY] #{_k + 1} seed={_feas_seeds[_k]} status={_fs.status_name(_fst)} wall={_fs.wall_time:.1f}s", flush=True)
            _k += 1
            if _fst in (cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.INFEASIBLE):
                break
        _job_check_cancel()
        if _fst in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            _improved = False
            _left = _solve_deadline - _gtime.time()
            if _left >= 20:
                try:
                    model.clear_hints()
                except AttributeError:
                    model.proto.solution_hint.Clear()
                _sol = list(_fs.response_proto.solution)
                model.proto.solution_hint.vars.extend(range(len(_sol)))
                model.proto.solution_hint.values.extend(_sol)
                _os = _build_solver(seed=_used_seed)
                _os.parameters.max_time_in_seconds = _left
                # 起點是「完整且合格」的班表 → 不可開 repair_hint(實測開了會 25 秒接不上起點;關掉約 12 秒接上)
                _os.parameters.repair_hint = False
                _ost = _os.solve(model)
                print(f"[FEAS-IMPROVE] 以可行解為起點最佳化 status={_os.status_name(_ost)} wall={_os.wall_time:.1f}s", flush=True)
                if _ost in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    solver, status, _improved = _os, _ost, True
            if not _improved:
                _diag_preset = (_fs, _fst)
        elif _fs is not None:
            _diag_preset = (_fs, _fst)   # INFEASIBLE(可取衝突核心)或全部逾時(UNKNOWN)
        _job_check_cancel()
    _main_obj = None
    _local_snapshot_fallback = None   # 保留變數但不再使用(改用 fresh solver 復原)
    _rescued_objective = None         # 保留變數但不再使用
    _main_bound = None
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        try:
            _obj = solver.objective_value
            _bound = solver.best_objective_bound
            _gap_pct = abs((_obj - _bound) / _obj * 100) if _obj != 0 else 0
            _gap_str = f"{_gap_pct:.1f}%" if _obj != 0 else "N/A"
            print(f"[SOLVE] objective={_obj:.0f}  best_bound={_bound:.0f}  gap={_gap_str}")
            _main_obj = _obj
            _main_bound = _bound
        except Exception as _e:
            print(f"[SOLVE] objective log failed: {_e}")

    # ── 局部 re-solve:gap > 20% 時挑分數最高的護理師,固定其他人,再 solve
    # 目的:突破 local minima。目標函式 20+ 項太複雜 solver 卡住,縮小問題空間讓 solver focus
    _local_enabled = pen("LOCAL_RESOLVE_ENABLED", 1)
    _local_seconds = pen("LOCAL_RESOLVE_SECONDS", 60)
    _local_hotspots = pen("LOCAL_RESOLVE_HOTSPOTS", 5)
    _local_min_gap = pen("LOCAL_RESOLVE_MIN_GAP", 20)  # gap % 閾值
    if _local_enabled > 0 and _main_obj is not None and status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        try:
            _cur_gap = abs((_main_obj - solver.best_objective_bound) / _main_obj * 100) if _main_obj != 0 else 0
        except Exception:
            _cur_gap = 0
        if _cur_gap > _local_min_gap:
            print(f"[LOCAL-RESOLVE] gap={_cur_gap:.1f}% > {_local_min_gap}%,啟動局部 re-solve")
            # 1. 提取當前解
            _cur_sol: dict = {}
            for _m in range(M):
                for _t in range(n):
                    _cur_sol[(_m, _t)] = solver.value(x[_m][_t])
            # 2. 挑熱點:估算每人「段數+短塊」懲罰,半職除外
            _nurse_scores = []
            _seg_pen_c = pen("SEGMENT_PENALTY", 5000)
            for _m in range(M):
                if nurses[_m].get("halftime"):
                    continue
                _score = 0
                _work_seq = [_cur_sol[(_m, _t)] for _t in range(n) if _cur_sol[(_m, _t)] < 3]
                # 段數
                for _s in (0, 1, 2):
                    _segs = 0; _prev = None
                    for _v in _work_seq:
                        if _v == _s and _prev != _s:
                            _segs += 1
                        _prev = _v
                    if _segs > 1:
                        _score += (_segs - 1) * _seg_pen_c
                # 短塊(1 天孤立)
                for _t in range(1, n - 1):
                    if _cur_sol[(_m, _t)] < 3 and _cur_sol[(_m, _t-1)] == 3 and _cur_sol[(_m, _t+1)] == 3:
                        _score += 4000
                _nurse_scores.append((_score, _m))
            _nurse_scores.sort(reverse=True)
            _hotspots = set(_m for _sc, _m in _nurse_scores[:_local_hotspots] if _sc > 0)
            _hs_names = [nurses[_m].get('name', '?') for _m in _hotspots]
            print(f"[LOCAL-RESOLVE] hotspots={_hs_names}")
            if _hotspots:
                # 3. 固定非熱點所有 cell(add == cur_sol,原可行解仍滿足)
                for _m in range(M):
                    if _m in _hotspots:
                        continue
                    for _t in range(n):
                        model.add(x[_m][_t] == _cur_sol[(_m, _t)])
                # 4. 快照主 solve 的解(re-solve 若更差,fallback 用這個)
                _main_snapshot = {(_m, _t): _cur_sol[(_m, _t)] for _m in range(M) for _t in range(n)}
                # 加 hint 引導 solver 從主解起點微調(避免亂走)
                # ⚠ 先清掉外部 warm-start 已加的 hint,避免同一變數重複 hint → MODEL_INVALID
                try:
                    model.clear_hints()   # OR-Tools 9.x+
                except AttributeError:
                    try:
                        model.proto.solution_hint.Clear()   # 舊版 API
                    except Exception:
                        pass
                try:
                    for _m in range(M):
                        for _t in range(n):
                            model.add_hint(x[_m][_t], _cur_sol[(_m, _t)])
                except Exception:
                    pass
                # 5. re-solve
                solver.parameters.max_time_in_seconds = _local_seconds
                _new_status = solver.solve(model)
                print(f"[LOCAL-RESOLVE] status={solver.status_name(_new_status)}  wall_time={solver.wall_time:.1f}s")
                _accepted = False
                if _new_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    _new_obj = solver.objective_value
                    _new_bound = solver.best_objective_bound
                    _new_gap = abs((_new_obj - _new_bound) / _new_obj * 100) if _new_obj != 0 else 0
                    _improve = (_main_obj - _new_obj) / abs(_main_obj) * 100 if _main_obj != 0 else 0
                    # 只在真的改善才 accept re-solve;否則保留主解(避免 re-solve 給更差)
                    if _new_obj < _main_obj:
                        print(f"[LOCAL-RESOLVE] objective {_main_obj:.0f} → {_new_obj:.0f}  (改善 {_improve:.1f}%,新 gap {_new_gap:.1f}%) ACCEPTED")
                        status = _new_status
                        _accepted = True
                    else:
                        print(f"[LOCAL-RESOLVE] objective {_main_obj:.0f} → {_new_obj:.0f}  (未改善,fallback 到主解 snapshot)")
                else:
                    # MODEL_INVALID / UNKNOWN / INFEASIBLE:local-resolve 讓 solver 內部值失效,必須 fallback
                    print(f"[LOCAL-RESOLVE] status={solver.status_name(_new_status)} 非可行,fallback 到主解 snapshot")

                if not _accepted:
                    # 鎖 snapshot 硬約束,並用「新 solver 實例」重解,避免舊 solver 內部污染的 value() 亂數
                    _restore_ok = False
                    try:
                        for (_m, _t), _v in _main_snapshot.items():
                            try: model.add(x[_m][_t] == _v)
                            except Exception: pass
                        _fresh_solver = cp_model.CpSolver()
                        _fresh_solver.parameters.max_time_in_seconds = 30.0
                        _fresh_solver.parameters.num_search_workers = 8
                        _restore_status = _fresh_solver.solve(model)
                        print(f"[LOCAL-RESOLVE] fresh solver restore status={_fresh_solver.status_name(_restore_status)}")
                        if _restore_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                            solver = _fresh_solver   # ← 關鍵:切換到新 solver,後續所有 solver.value() 都乾淨
                            status = _restore_status
                            _restore_ok = True
                    except Exception as _e:
                        print(f"[LOCAL-RESOLVE] snapshot 復原例外: {_e}")
                    if not _restore_ok:
                        # 連 fresh solver 都復原不了 → 模型已完全污染,只能報錯讓上層走 diag 救援
                        print("[LOCAL-RESOLVE] snapshot 復原完全失敗,交給 diag 救援")
                        status = cp_model.UNKNOWN   # 讓下方 diag rescue 接手

    # ── 主解失敗（UNKNOWN 逾時 或 INFEASIBLE）：跑一次「純可行性」診斷解。
    #    移除目標函數（最佳化才是主要負擔）＋較短時限，讓求解器能真正判定可行性：
    #    可行 → 把此可行解救回來當結果（未最佳化）；不可行 → 供下方取 infeasible core 點名衝突。
    diag_solver = None
    diag_status = None
    rescued_warning = None
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE) and assume_reg and _diag_preset is not None:
        diag_solver, diag_status = _diag_preset
        print(f"[SOLVE-DIAG] 沿用可行性短跑結果 status={diag_solver.status_name(diag_status)}")
    elif status not in (cp_model.OPTIMAL, cp_model.FEASIBLE) and assume_reg:
        try:
            # 移除 objective 讓 solver 只做可行性判定;新版 OR-Tools 用 clear_objective(),舊版 model.proto.ClearField
            _cleared = False
            try:
                model.clear_objective()  # OR-Tools ≥ 9.10
                _cleared = True
            except AttributeError:
                pass
            if not _cleared:
                try:
                    model.proto.ClearField("objective")  # 舊版 API
                    _cleared = True
                except AttributeError:
                    pass
            if not _cleared:
                # 最終 fallback:重設 minimize 為常數(等效清除)
                model.minimize(0)
            diag_solver = cp_model.CpSolver()
            diag_solver.parameters.max_time_in_seconds = max(30.0, min(float(os.getenv("DIAG_SOLVE_SECONDS", "180")), _solve_deadline - _gtime.time()))
            diag_solver.parameters.num_workers = 8
            diag_status = diag_solver.solve(model)
            print(f"[SOLVE-DIAG] status={diag_solver.status_name(diag_status)}  wall_time={diag_solver.wall_time:.1f}s")
        except Exception as _e:
            print(f"[SOLVE-DIAG] 診斷解失敗: {_e}")
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE) and diag_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        solver = diag_solver
        status = diag_status
        rescued_warning = ("此版在時限內無法完成最佳化，改用「可行但未最佳化」的班表："
                           "所有硬規則（含固定班／一例一休等）皆已滿足，但順班、公平、班次比例等軟目標未經優化，"
                           "數據可能較差。可改選其他版本，或減少已確認/預班衝突後重試。")
        print("[SOLVE-DIAG] 採用診斷可行解（救援）")

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        violations: list[str] = []

        # 0. Infeasible core：求解器回報「實際互相矛盾的硬規則」（最精準，直接點名規則+護理師+週次/日期）。
        #    優先用診斷解證明的無解（較可靠）；診斷解也逾時則視為模型過難、非明確衝突。
        core_labels: list[str] = []
        _core_solver = (diag_solver if diag_status == cp_model.INFEASIBLE
                        else solver if status == cp_model.INFEASIBLE else None)
        if _core_solver is not None and assume_reg:
            try:
                idx_map = {lit.index: lbl for lit, lbl in assume_reg}
                seen: set[str] = set()
                for i in _core_solver.sufficient_assumptions_for_infeasibility():
                    lbl = idx_map.get(i) or idx_map.get(abs(i))
                    if lbl and lbl not in seen:
                        seen.add(lbl)
                        core_labels.append(lbl)
            except Exception as _e:
                print(f"[SOLVE] core 解析失敗: {_e}")
            # Log 衝突核心到 Railway logs,方便診斷
            if core_labels:
                print(f"[INFEASIBLE-CORE] 發現 {len(core_labels)} 條衝突硬規則:")
                for _lbl in core_labels[:20]:
                    print(f"  ⚠ {_lbl}")
                if len(core_labels) > 20:
                    print(f"  … 另有 {len(core_labels) - 20} 條")
            else:
                print(f"[INFEASIBLE-CORE] 無法取得 core(diag 可能 timeout);main status={solver.status_name(status)} diag status={diag_solver.status_name(diag_status) if diag_solver else 'N/A'}")
        if not core_labels and diag_status is not None and diag_status not in (
            cp_model.INFEASIBLE, cp_model.OPTIMAL, cp_model.FEASIBLE
        ):
            violations.append("求解器在時限內無法判定此組合是否可行（模型過大或過難），並非明確的規則衝突；"
                              "建議減少人力變動、縮短週期，或放寬部分軟規則後重試")
        if core_labels:
            shown = core_labels[:12]
            more = f"（另有 {len(core_labels) - 12} 項同類）" if len(core_labels) > 12 else ""
            violations.append("以下規則同時成立時互相矛盾（無法全部滿足）：" + "；".join(shown) + more)

        # 1. 護理師人數 vs 每日總需求
        max_daily_demand = max(day_d[t] + day_e[t] + day_n[t] for t in range(n))
        if M < max_daily_demand:
            violations.append(f"護理師總數（{M}人）少於單日最高需求（{max_daily_demand}人）")

        # 2. 每位臨床護理師可排工作天數 vs 總工作需求（新人不佔臨床人力名額，故不計入）
        # 可排工作天數上限 = n - 最少休假天數
        min_off_per_nurse = max(1, n // 7)  # 每週至少 1 天休
        max_work_per_nurse = n - min_off_per_nurse
        M_clin = M - len(trainee_set)
        max_total_work = M_clin * max_work_per_nurse
        if total_work_demand > max_total_work:
            violations.append(
                f"總工作需求（{total_work_demand}班次）超過臨床護理師可排上限"
                f"（{M_clin}人 × {max_work_per_nurse}天 = {max_total_work}班次；不含新人）"
            )

        # 3. 每日各班需求 vs 可排該班「臨床」護理師數（不含新人）
        def capable_for(si: int) -> int:
            return sum(
                1 for m in range(M)
                if m not in trainee_set
                and si in {SI.get(s) for s in SHIFT_ALLOWED.get(nurses[m].get("attr", "輪班DEN"), WORK_SHIFTS)}
            )
        capable_d = capable_for(0)
        capable_e = capable_for(1)
        capable_n = capable_for(2)
        for t in range(n):
            if day_d[t] > capable_d:
                violations.append(f"{cycle_dates[t]}：D班需要{day_d[t]}人但只有{capable_d}人可排D班")
                break
            if day_e[t] > capable_e:
                violations.append(f"{cycle_dates[t]}：E班需要{day_e[t]}人但只有{capable_e}人可排E班")
                break
            if day_n[t] > capable_n:
                violations.append(f"{cycle_dates[t]}：N班需要{day_n[t]}人但只有{capable_n}人可排N班")
                break

        # 4. 連班上限是否太嚴
        if max_consec > 0 and max_consec < 3:
            violations.append(f"連續上班上限（{max_consec}天）過低，難以滿足每日需求")

        # 5. 一例一休（硬規則）：每位臨床護理師每週至少 2 天休 → 可排天數上限下降（不含新人）
        if one_in_seven:
            num_weeks = max(1, len(weeks))
            max_work_2off = max(0, n - 2 * num_weeks)
            if total_work_demand > M_clin * max_work_2off:
                violations.append(
                    f"「一例一休」為硬規則（每人每週至少 2 天休）使可排天數下降："
                    f"總工作需求（{total_work_demand}班次）超過臨床可排上限"
                    f"（{M_clin}人 × {max_work_2off}天 = {M_clin * max_work_2off}班次；不含新人）。"
                    f"建議取消勾選一例一休、增加人力或降低各班需求人數"
                )

        # 6. leader/second 人力是否足以滿足 S11/S12 硬規則
        _snames = ["白班D", "小夜E", "大夜N"]
        for si in range(3):
            has_demand = any([day_d, day_e, day_n][si][t] > 0 for t in range(n))
            if not has_demand:
                continue
            n_leader = len(_capable_leaders[si])
            n_second = len(_capable_seconds[si])
            if n_leader == 0:
                violations.append(f"{_snames[si]}沒有任何可上此班的 leader，無法滿足『每班至少 1 位 leader』硬規則（請指派 leader 或放寬此規則）")
            elif n_leader == 1:
                violations.append(f"{_snames[si]}只有 1 位可上此班的 leader，硬性要求他每天在班，扣掉輪休後幾乎不可能（建議增加 leader 或放寬）")
            if n_second < 2:
                violations.append(f"{_snames[si]}可上此班的 leader/second 不足 2 位(目前 {n_second} 位),無法滿足『每日至少 2 位 leader/second』硬規則")

        # 優先顯示預先偵測到的具體衝突
        if pre_conflicts:
            detail = "⚠ 無法生成班表，發現以下衝突：\n" + "\n".join(pre_conflicts)
        elif violations:
            detail = "⚠ 無法生成符合所有規則的班表。診斷結果：" + "；".join(violations)
        else:
            # 找不到明確衝突,提供更具體的檢查方向讓使用者知道從哪裡下手
            # H7/H8 leader/second 人力狀況（已在上方 diagnostic 準備好 _capable_leaders / _capable_seconds）
            _sn = ["D班", "E班", "N班"]
            _reqs = [daily_d, daily_e, daily_n]
            _ldr_lines = []
            for si in range(3):
                if _reqs[si] > 0:
                    _nl = len(_capable_leaders[si]) if _capable_leaders else 0
                    _ns = len(_capable_seconds[si]) if _capable_seconds else 0
                    _mark = ""
                    if _nl < 1: _mark = " ← H7 缺 leader!"
                    elif _nl == 1: _mark = " ← 只 1 leader,幾乎不可能每天在班"
                    elif _ns < 2: _mark = " ← H8 缺 leader+second!"
                    _ldr_lines.append(f"    {_sn[si]}: leader {_nl} 人 · leader+second {_ns} 人{_mark}")
            _ldr_block = "\n".join(_ldr_lines) if _ldr_lines else "    (無需求)"

            # 離職者資訊附加到失敗訊息(幫助用戶確認 solver 是否感知到)
            _term_block = ""
            if dep_info:
                _term_lines = []
                for _uid, _info in dep_info.items():
                    _nm = next((x.get("name") for x in nurses if x["uid"] == _uid), _uid)
                    _term_lines.append(
                        f"    {_nm}:eff_days={_info['eff_days']}、min_off={_info['min_off']}、max_off={_info['max_off']}"
                    )
                _term_block = (
                    f"\n🚪 離職者處理({len(dep_info)} 人):\n"
                    + "\n".join(_term_lines)
                    + "\n    (離職日之後鎖 OFF、H7/H14/S11 跳過、OFF quota 用對照表)\n"
                )

            detail = (
                "⚠ 無法生成班表,但系統無法定位到明確的單一衝突點。可能原因分三大類:\n\n"
                + _term_block +
                "🔴 A. 人力不足(較常見)\n"
                f"  · 每班每日人數(S1):臨床 {M - len(trainee_set)} 人(不含新人),每日總需求 D+E+N = {sum([daily_d, daily_e, daily_n])} 人\n"
                f"  · Leader/資深供給量(H7/H8):以下數字為「屬性允許上此班」的人數上限(供給),不是每日需求。硬規則是「每日至少 1 leader;D/E/N 每日至少 2 leader+second」:\n"
                f"{_ldr_block}\n"
                "    (例:D班 leader 12 人 = 共 12 位 leader 的屬性允許上 D 班,每日需求只要排到其中 1 位即可)\n"
                "  · 檢查排班規則 tab:各班每日人數是否設太高?一例一休是否勾選(勾選會降低可排天數)?\n"
                "  · 檢查帳號管理:是否有人被漏勾「輪班屬性」導致某班沒人可排?leader/second 職位是否指派夠?\n\n"
                "🟠 B. 預班/已確認資料互相衝突\n"
                "  · 手動填寫 tab 檢查是否有:E→D 或 N→E/D 反向班沒隔 OFF、某週已鎖 3 種以上班別、某人連續上班超過設定上限\n"
                "  · 若已確認格子多,先取消確認再生成\n\n"
                "🟡 C. 其他\n"
                "  · 固定班偏離設 0(未勾)+ 固定 D 人數不夠當日 D 需求時會失敗\n"
                "  · 選試 balanced 版本(若失敗於 fair,fair 版對固定班特別嚴)\n"
                "  · 減少人力變動、縮短週期後重試"
            )
            if one_in_seven:
                detail += "\n\n💡 快速解:試著在「排班規則」取消「一例一休」勾選,若能排出代表就是週休 2 天卡住"
        # prefill_conflicts 只在「真 INFEASIBLE(有 core)」時才列為主因;
        # timeout(UNKNOWN)時列出容易誤導使用者(這些預班已由例外日機制處理,並非失敗主因)
        _truly_infeasible = bool(core_labels) or diag_status == cp_model.INFEASIBLE or status == cp_model.INFEASIBLE
        if prefill_conflicts and _truly_infeasible:
            detail += (
                "\n\n💡 以下預填班別與輪班屬性不符,系統已由【例外日機制】接受(不影響該格本身),"
                "但集中出現時會擠壓其他規則空間(如 H4 每週≤2 種班、比例上限、連 6 等),"
                "若本次排不出可優先考慮改成屬性相符的班別、改用「班別限制」功能,或調整輪班屬性:\n"
                + "\n".join(prefill_conflicts)
            )
        elif prefill_conflicts:
            # timeout 情境:只提示存在但不強調是主因
            detail += "\n\n💡 提示:以下預班有屬性衝突已由例外日機制處理,不是本次失敗主因;調整可讓班表更整齊:\n" + "\n".join(prefill_conflicts[:3]) + (f"\n(另有 {len(prefill_conflicts)-3} 項)" if len(prefill_conflicts) > 3 else "")

        # ── 自動診斷:確定無解時,用診斷模式找出「最小衝突集合」並用白話放在最上面
        if not explain and _truly_infeasible and os.getenv("EXPLAIN_DISABLED") != "1":
            try:
                _ex = generate_schedule(
                    profile=profile, seed=seed, debug_skip=debug_skip,
                    skip_locks_for=skip_locks_for, skip_cells=skip_cells,
                    explain=1, body={}, current_user=current_user,
                )
                _card = _format_explain_card(_ex)
                if _card:
                    detail = _card + "\n\n────────────\n(以下為一般性檢查清單)\n" + detail
            except Exception as _exe:
                print(f"[EXPLAIN] 自動診斷失敗: {_exe}")
                import traceback; traceback.print_exc()

        if _precheck.get("critical"):
            detail = ("🔎 預先檢查找到以下一定要先處理的問題(改掉後再生成):\n"
                      + "\n".join(f"  • {x}" for x in _precheck["critical"])
                      + "\n\n────────────\n" + detail)
        raise HTTPException(400, detail)

    # ── SA post-processing (Phase 1): swap 2 nurses same-day work shifts
    # 只在 solve 成功時跑;不會讓解更差(best-so-far 機制);典型節省 20-40% 軟分
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE) and pen("SA_ENABLED", 1) > 0:
        try:
            from sa_polish import sa_polish, SAContext

            # 取當前解
            _sa_assign: dict = {}
            for _m in range(M):
                for _t in range(n):
                    try:
                        _sa_assign[(_m, _t)] = int(solver.value(x[_m][_t]))
                    except Exception:
                        _sa_assign[(_m, _t)] = 3

            # 建 fixed_cells:所有 existing 中有 shift 被鎖的格
            _sa_fixed_cells: set = set()
            for _mi, _nu in enumerate(nurses):
                _uid = _nu["uid"]
                for _t, _d_str in enumerate(cycle_dates):
                    _key = (_uid, _d_str)
                    if _key in existing:
                        _row = existing[_key]
                        if _row.get("shift"):
                            # confirmed + overwrite_confirmed 不鎖(但 overwrite_confirmed=False 恆定)
                            if not (_row.get("confirmed") and overwrite_confirmed):
                                _sa_fixed_cells.add((_mi, _t))
                    # 第一天 lock:若 lock_first_day 且 t==0 且無 existing → 也不鎖(讓 SA 可動)
                    #   若有 existing 已由上一段涵蓋
            # ★ bug fix:shift_restrictions 格也鎖住,否則 SA 會把 CP-SAT 排好的 D 換成 attr 允許但限制禁的 E
            # 「不要某班」與「預約 OFF 前一天」的格也鎖住:SA 的評分不認得這兩條,避免偷換
            _extra_locked = 0
            for (_mi, _t) in ([(_c[0], _c[1]) for _c in _preoff_cells]
                              + [(_m2, _t2) for _m2 in range(M) for _t2, _d2 in enumerate(cycle_dates)
                                 if (_avoid_map.get(nurses[_m2].get("uid")) or {}).get(_d2)]):
                if (_mi, _t) not in _sa_fixed_cells:
                    _sa_fixed_cells.add((_mi, _t)); _extra_locked += 1
            if _extra_locked:
                print(f"[SA] 不要某班/預約OFF前一天 鎖格 {_extra_locked} 格", flush=True)
            if _sr_banned_cells:
                _sr_locked = 0
                for (_mi, _t), _banned in _sr_banned_cells.items():
                    _cur = _sa_assign.get((_mi, _t), 3)
                    # 當前 solver 值在禁班集合中代表 CP-SAT 已違反(理論上不該發生);否則鎖住防 SA 偷換
                    if _cur not in _banned:
                        if (_mi, _t) not in _sa_fixed_cells:
                            _sa_fixed_cells.add((_mi, _t))
                            _sr_locked += 1
                if _sr_locked:
                    print(f"[SA] 班別限制鎖格 {_sr_locked} 格(SA 不可動)", flush=True)
            # 每人 attr 相關資訊
            _sa_attr_map = {_m: (nurses[_m].get("attr") or "輪班DEN") for _m in range(M)}
            _sa_halftime = {_m: bool(nurses[_m].get("halftime")) for _m in range(M)}
            _sa_trainee = set(trainee_set)
            _sa_is_leader = {_m: (nurses[_m].get("level") == "leader") for _m in range(M)}
            # D/E/N 班資深統一(leader+second);third 層級已移除
            _sa_is_ls_d  = {_m: (nurses[_m].get("level") in ("leader", "second")) for _m in range(M)}
            _sa_is_ls_en = _sa_is_ls_d

            # allowed_si per nurse(含 3=OFF)
            _sa_allowed_si: dict = {}
            for _m in range(M):
                _attr = _sa_attr_map[_m]
                _allowed = SHIFT_ALLOWED.get(_attr, WORK_SHIFTS)
                _sa_allowed_si[_m] = {SI[_s] for _s in _allowed} | {3}
            _sa_fixed_si = {_m: FIXED_SHIFT_MAP.get(_sa_attr_map[_m]) for _m in range(M)}
            _sa_dev_cap = {_m: 0 for _m in range(M)}
            # H21 沒休就換硬上限(與 CP-SAT 同規則:單班種、固定班不套用;離職者也套用)
            _sa_dsw_cap_val = pen("DIRECT_SWITCH_HARD_CAP", 1)
            _sa_direct_cap: dict = {}
            for _m in range(M):
                _attr = _sa_attr_map[_m]
                _ntypes = len([c for c in SHIFT_ALLOWED.get(_attr, WORK_SHIFTS) if c in WORK_SHIFTS])
                if _ntypes <= 1 or FIXED_SHIFT_MAP.get(_attr) is not None:
                    _sa_direct_cap[_m] = -1
                else:
                    _sa_direct_cap[_m] = _sa_dsw_cap_val

            # 建 ratio pairs per nurse(依 attr 建 2/3 pairs)
            def _sa_r(attr_key: str, generic_key: str, uid: str) -> int:
                _ov = ratio_overrides.get(uid, {})
                v = _ov.get(generic_key)
                if v is None:
                    v = ratio.get(attr_key)
                return max(1, int(v) if v is not None else 1)
            _sa_pairs: dict = {}
            for _m, _nu in enumerate(nurses):
                _attr = _sa_attr_map[_m]
                _uid = _nu["uid"]
                _p = []
                if _attr == "輪班DE":
                    _p.append((0, _sa_r("de_d", "D", _uid), 1, _sa_r("de_e", "E", _uid)))
                elif _attr == "輪班DN":
                    _p.append((0, _sa_r("dn_d", "D", _uid), 2, _sa_r("dn_n", "N", _uid)))
                elif _attr == "輪班EN":
                    _p.append((1, _sa_r("en_e", "E", _uid), 2, _sa_r("en_n", "N", _uid)))
                elif _attr == "輪班DEN":
                    _rd = _sa_r("den_d", "D", _uid); _re = _sa_r("den_e", "E", _uid); _rn = _sa_r("den_n", "N", _uid)
                    _p.append((0, _rd, 1, _re))
                    _p.append((0, _rd, 2, _rn))
                    _p.append((1, _re, 2, _rn))
                _sa_pairs[_m] = _p

            _sa_ctx = SAContext(
                M=M, n=n,
                attr_map=_sa_attr_map,
                halftime=_sa_halftime,
                trainee=_sa_trainee,
                is_leader=_sa_is_leader,
                is_leader_or_second_d=_sa_is_ls_d,
                is_leader_or_second_en=_sa_is_ls_en,
                level_from_t={_m: next((_t for _t in range(n) if _level_active_on_day(_m, _t)), n) for _m in range(M) if nurses[_m].get("level_effective_from")},
                allowed_si=_sa_allowed_si,
                dev_cap_rot=_sa_dev_cap,
                fixed_si=_sa_fixed_si,
                fixed_cells=_sa_fixed_cells,
                admin_cells=admin_cells,
                day_d=day_d, day_e=day_e, day_n=day_n,
                max_consec=max_consec,
                weekly_ranges=weeks,
                hist_si=hist_si,
                ratio_pairs=_sa_pairs,
                seg_pen=int(pen("SEGMENT_PENALTY", 5000) * SWITCH_MULT),
                ultra_pen=int(pen("ULTRA_SHORT_BLOCK_PENALTY", 3000) * SWITCH_MULT),
                short_pen=int(pen("SHORT_BLOCK_PENALTY", 800) * SWITCH_MULT),
                dist_pen=int(pen("DIST_PENALTY", 1000) * FAIR_MULT),
                max_seconds=pen_float("SA_SECONDS", 30.0),
                max_iter=pen("SA_MAX_ITER", 100000),
                T0=pen_float("SA_T0", 10000.0),
                cooling=pen_float("SA_COOLING", 0.9995),
                no_improve_limit=pen("SA_NO_IMPROVE", 20000),
                seed=_used_seed,
                direct_cap=_sa_direct_cap,
                direct_total_cap=pen("DIRECT_SWITCH_TOTAL_CAP", 0),
                direct_pen=int(pen("DIRECT_SWITCH_PENALTY", 5000) * SWITCH_MULT),
            )
            _sa_start = dict(_sa_assign)   # sa_polish 會原地改 assign,先留起點
            _sa_best, _sa_stats = sa_polish(_sa_assign, _sa_ctx, logger=print)

            # ── SA 後總檢查:把 SA 結果每格固定,丟回「乾淨模型」驗證全部硬規則。
            #    有任何一條被破壞(或驗不出來) → 整份丟棄,改用 CP-SAT 原解。
            _sa_changed = sum(1 for k, v in _sa_best.items() if _sa_start.get(k) != v)
            _sa_ok = True
            if _sa_changed == 0 and not os.getenv("SA_GUARD_FORCE"):
                print("[SA-GUARD] SA 沒有改動任何格,略過檢查")
            elif _model_pristine is None:
                _sa_ok = False
                print("[SA-GUARD] 無乾淨模型可驗證,保守丟棄 SA 結果")
            else:
                try:
                    _gm = _model_pristine.clone()
                    try:
                        _gm.clear_objective()
                    except AttributeError:
                        _gm.minimize(0)
                    try:
                        _gm.clear_hints()
                    except AttributeError:
                        pass
                    for (_m, _t), _v in _sa_best.items():
                        _xv = x[_m][_t]
                        if not isinstance(_xv, int):
                            _gm.add(_xv == int(_v))
                    _gs = cp_model.CpSolver()
                    _gs.parameters.max_time_in_seconds = pen_float("SA_GUARD_SECONDS", 20.0)
                    _gs.parameters.num_workers = 8
                    _gst = _gs.solve(_gm)
                    _sa_ok = _gst in (cp_model.OPTIMAL, cp_model.FEASIBLE)
                    print(f"[SA-GUARD] 改動 {_sa_changed} 格,硬規則驗證 status={_gs.status_name(_gst)} "
                          f"wall={_gs.wall_time:.1f}s → {'採用 SA 結果' if _sa_ok else '丟棄 SA 結果,改用 CP-SAT 原解'}")
                except Exception as _ge:
                    _sa_ok = False
                    print(f"[SA-GUARD] 驗證例外,保守丟棄 SA 結果: {_ge}")
            # 用 SA 結果覆寫,讓 _xval 讀新解;驗證失敗則還原成 CP-SAT 起點
            _local_snapshot_fallback = _sa_best if _sa_ok else _sa_start
        except Exception as _sa_e:
            print(f"[SA] polish 失敗,fallback 到 CP-SAT 解: {_sa_e}")
            import traceback; traceback.print_exc()

    # ── 解析結果
    SHIFT_NAMES = ["D", "E", "N", "OFF"]
    def _xval(m: int, t: int) -> int:
        """安全讀取 x[m][t] 的值:優先讀 snapshot fallback,並 clamp 到 [0,3] 防呆。"""
        if _local_snapshot_fallback is not None:
            v = _local_snapshot_fallback.get((m, t), 3)
        else:
            v = solver.value(x[m][t])
        try:
            v = int(v)
        except (TypeError, ValueError):
            v = 3
        return max(0, min(3, v))
    schedules: dict[str, list[str]] = {}
    _extra_v_count: dict[str, int] = {}   # uid → 額外特休 V 天數
    for m, nurse in enumerate(nurses):
        sched = [SHIFT_NAMES[_xval(m, t)] for t in range(n)]
        # 額外特休:超過基本配額的休假改標 V(SA 只換上班格,不影響休假格,所以讀 solver 值即可)
        for t in range(n):
            _evv = ev_vars.get((m, t))
            if _evv is not None and sched[t] == "OFF":
                try:
                    if int(solver.value(_evv)) == 1:
                        sched[t] = EXTRA_V_CODE
                        _extra_v_count[nurse["uid"]] = _extra_v_count.get(nurse["uid"], 0) + 1
                except Exception:
                    pass
        # 還原特休、指定休（不被 CP-SAT 覆蓋，從 existing 讀回）
        for t, d_str in enumerate(cycle_dates):
            key = (nurse["uid"], d_str)
            if key in existing:
                orig = existing[key].get("shift") or "OFF"
                if orig in LEAVE_ADJUST:
                    sched[t] = orig  # 放假/調整類：保留原班碼
                elif orig in ADMIN_SHIFTS:
                    sched[t] = orig  # 行政班：保留原班碼
                elif orig in REST_CODES and orig != "OFF":
                    sched[t] = orig  # 應休類（如半）：保留原班碼
        # 離職後的天數:內部模型鎖為 OFF(方便 CP-SAT 建模),但對外顯示用「-」代表離職,
        # 這樣前端/報表不會把離職後日子誤算成休假、也不會跟 rule7/iso_per 概念混淆
        _dep_rend = dep_info.get(nurse["uid"])
        if _dep_rend:
            _eff_rend = _dep_rend["eff_days"]
            for _t in range(_eff_rend, n):
                sched[_t] = "-"
        schedules[nurse["uid"]] = sched

    # ── 人力不足警告(改用「實際計算」而不是 solver 決策變數,避免 solver FEASIBLE 時 slack_var
    # 值大於實際少休天數導致警告不準)
    warnings: list[str] = []
    # 系統規則狀態(無條件顯示一行,確定使用者可見這些規則有被讀到)
    warnings.append(
        f"ℹ 系統規則讀取:班別限制 {len(_shift_restrictions_list)} 條、王不見王 {len(_forbidden_pairs_list)} 條、本期多休名單 {len(_extra_off_uids)} 人"
    )
    # 離職者狀態診斷(無論成功失敗都顯示,幫助診斷)
    if dep_info:
        _dep_lines = []
        for _uid, _info in dep_info.items():
            _nm = next((x.get("name") for x in nurses if x["uid"] == _uid), _uid)
            _dep_lines.append(
                f"{_nm}:eff_days={_info['eff_days']}, min_off={_info['min_off']}, max_off={_info['max_off']}, holiday={_info.get('holiday_in_service', 0)}"
            )
        warnings.append(f"ℹ 離職者處理:{len(dep_info)} 人(" + "; ".join(_dep_lines) + ")")
    # 額外特休 V(超過基本 OFF 配額的休假)
    if _extra_v_count:
        _uid2name = {x["uid"]: (x.get("name") or x["uid"]) for x in nurses}
        warnings.append("ℹ 額外特休 V(超過基本 OFF 配額的休假,Excel 淡紫色):"
                        + "、".join(f"{_uid2name.get(u, u)} {c} 天" for u, c in _extra_v_count.items()))
    if _extra_rules_diag:
        warnings.extend(_extra_rules_diag)
    # ── 多餘 OFF 分配名單:每人實際結果診斷(為什麼沒多拿 OFF?一眼看出)
    if _extra_off_uids:
        _extra_lines: list[str] = []
        _nurse_uids_in_solver = {n["uid"] for n in nurses}
        # 工具函式:計算某人的詳細狀態
        def _nurse_detail(mi: int) -> dict:
            n_ = nurses[mi]
            la_set = leave_adjust_per_m.get(mi, set())
            # 離職者:只算在職期間(離職後鎖的 OFF 不算),基本配額用離職者對照表 min_off
            _dep_d = dep_info.get(n_["uid"])
            _t_end = _dep_d["eff_days"] if _dep_d else n
            actual_off = sum(1 for _t in range(_t_end) if _xval(mi, _t) == 3 and _t not in la_set)
            is_ht = bool(n_.get("halftime"))
            quota = (_dep_d["min_off"] if _dep_d
                     else max(0, min(part_off if is_ht else full_off, n - len(la_set) - 1)))
            attr = n_.get("attr", "?")
            lvl = n_.get("level", "")
            # 預填工作鎖定格數(從 locked_si_counts_per_m 或 x value 推算)
            pre_work = len(locked_si_counts_per_m.get(mi, [0, 0, 0]))
            pre_work_days = sum(locked_si_counts_per_m.get(mi, [0, 0, 0]))
            # 她能上的班(從 attr 推)
            allowed_shifts = SHIFT_ALLOWED.get(attr, WORK_SHIFTS)
            # 是不是某人的導師?
            is_mentor = n_["uid"] in {nurses[t].get("mentor_uid") for t in trainee_set}
            return {
                "name": n_.get("name") or n_["uid"],
                "actual_off": actual_off,
                "quota": quota,
                "over": max(0, actual_off - quota),
                "attr": attr,
                "level": lvl,
                "is_ht": is_ht,
                "is_dep": n_["uid"] in dep_info,
                "pre_work_days": pre_work_days,
                "allowed_shifts": allowed_shifts,
                "is_mentor": is_mentor,
            }
        # 先算所有 leader 在各班的補位人數(S11 每班 ≥1 leader 的供給)
        _all_leaders = [i for i, nx in enumerate(nurses) if nx.get("level") == "leader" and i not in trainee_set]
        _leader_cap_per_shift = {}
        for si, sh in enumerate(["D", "E", "N"]):
            _leader_cap_per_shift[sh] = len([
                i for i in _all_leaders
                if sh in SHIFT_ALLOWED.get(nurses[i].get("attr", "?"), WORK_SHIFTS)
            ])
        for _uid in _extra_off_uids:
            if _uid not in _nurse_uids_in_solver:
                _extra_lines.append(f"❌ {_uid}:名單 UID 不在 solver 內")
                continue
            _mi = next(i for i, nx in enumerate(nurses) if nx["uid"] == _uid)
            d = _nurse_detail(_mi)
            _tags = []
            if d["is_ht"]: _tags.append("半職")
            if d["level"] == "leader": _tags.append("leader")
            elif d["level"] == "second": _tags.append("second")
            if d["attr"].startswith("固定"): _tags.append(d["attr"])
            if d["is_dep"]: _tags.append("離職")
            if d["is_mentor"]: _tags.append("導師")
            _tag_s = f"[{'/'.join(_tags)}]" if _tags else ""
            # 她能上的班別中,leader 補位人數
            _cap_detail = "、".join(f"{sh}{_leader_cap_per_shift.get(sh, 0)}人" for sh in d["allowed_shifts"])
            if d["over"] > 0:
                _extra_lines.append(
                    f"✅ {d['name']}{_tag_s}:基本 OFF {d['quota']}、實際休 {d['actual_off']}、**多拿 {d['over']} 天(排成特休 V)** ← 功能生效"
                )
            else:
                _reasons = []
                if d["level"] == "leader":
                    _reasons.append(f"leader 補位(可覆蓋她{_cap_detail}班)")
                if d["pre_work_days"] > 0:
                    _reasons.append(f"預填已鎖 {d['pre_work_days']} 格工作")
                if d["is_mentor"]:
                    _reasons.append("她是導師(軟約束跟隨新人)")
                if d["attr"].startswith("固定"):
                    _reasons.append(f"固定班 {d['attr']} 只能上 1 種班")
                _reason_s = "、".join(_reasons) if _reasons else "penalty 不夠強或其他人更優"
                _extra_lines.append(
                    f"⚠ {d['name']}{_tag_s}:基本 OFF {d['quota']}、實際休 {d['actual_off']}、多拿 0 天 ← 未生效\n      卡點:{_reason_s}"
                )
        # 對照組:實際 over > 0 的前 5 人(不管在不在名單),讓使用者看誰拿走了 OFF
        _all_over_rows: list[tuple[int, int, dict]] = []   # (over_days, mi, detail)
        for _mi_row, _ov_var in over_off_vars:
            _ov_val = solver.value(_ov_var)
            if _ov_val > 0:
                _all_over_rows.append((_ov_val, _mi_row, _nurse_detail(_mi_row)))
        _all_over_rows.sort(key=lambda x: -x[0])
        if _all_over_rows:
            _cmp_lines = []
            for _ov, _mi_row, d2 in _all_over_rows[:5]:
                _tags2 = []
                if d2["is_ht"]: _tags2.append("半職")
                if d2["level"] == "leader": _tags2.append("leader")
                elif d2["level"] == "second": _tags2.append("second")
                if d2["attr"].startswith("固定"): _tags2.append(d2["attr"])
                _cap2 = "、".join(f"{sh}{_leader_cap_per_shift.get(sh, 0)}人" for sh in d2["allowed_shifts"])
                _in_list = " ★名單人" if nurses[_mi_row]["uid"] in _extra_off_uids else ""
                _cmp_lines.append(
                    f"{d2['name']}[{'/'.join(_tags2) or '-'}]{_in_list}:多拿 {_ov} 天"
                    f"(預填 {d2['pre_work_days']} 格、leader 補位 {_cap2})"
                )
            _extra_lines.append("──── 📊 實際多拿 OFF 前 5 名對照 ────\n      " + "\n      ".join(_cmp_lines))
        warnings.append("🎁 多餘 OFF 分配結果:\n  " + "\n  ".join(_extra_lines))
    if _preoff_cells:
        _po_bad = []
        for (_mi, _tp, _to) in _preoff_cells:
            _sc = schedules.get(nurses[_mi]["uid"]) or []
            if _tp < len(_sc) and _sc[_tp] == "N":
                _d = cycle_dates[_to]
                _po_bad.append(f"{nurses[_mi].get('name')} {int(_d[5:7])}/{int(_d[8:10])}")
        if _po_bad:
            warnings.append("⚠ 預約 OFF 前一天仍排了 N(其他規則卡住無法避開,共 "
                            f"{len(_po_bad)} 格):" + "、".join(_po_bad))
        else:
            warnings.append(f"ℹ 預約 OFF 前一天不排 N:{len(_preoff_cells)} 格全部避開")
    if rescued_warning:
        warnings.append("⚠ " + rescued_warning)
    _slack_groups: dict[int, list[str]] = {}
    _no_reduce: list[str] = []
    for mi, slack_var, _ in off_slack_vars:
        nm = nurses[mi].get("name") or nurses[mi]["uid"]
        # 用 _xval 讀 SA 後的最新解,算實際 free_off (OFF/半),排除 LEAVE_ADJUST(V/員/喪/延休/補休/調移)
        # 因為 LA 也鎖成 x=3,若直接用 x==3 會把 V 也算「休」,誤判為沒減少
        _la_set_w = leave_adjust_per_m.get(mi, set())
        _actual_free_off = sum(1 for _t in range(n) if _xval(mi, _t) == 3 and _t not in _la_set_w)
        # 該人的應休 quota:半職 part_off、否則 full_off,再扣 la_count 上限
        _is_ht_w = bool(nurses[mi].get("halftime"))
        _guaranteed_w = part_off if _is_ht_w else full_off
        _la_cnt_w = len(_la_set_w)
        _quota_w = max(0, min(_guaranteed_w, n - _la_cnt_w - 1))
        _actual_reduce = max(0, _quota_w - _actual_free_off)
        if _actual_reduce > 0:
            _slack_groups.setdefault(_actual_reduce, []).append(nm)
        else:
            _no_reduce.append(nm)
    if _slack_groups:
        _lines: list[str] = []
        for _days in sorted(_slack_groups.keys(), reverse=True):
            _lines.append(f"減 {_days} 天:{'、'.join(_slack_groups[_days])}")
        if _no_reduce:
            _lines.append(f"沒減少:{'、'.join(_no_reduce)}")
        warnings.append("⚠ 人力不足,以下護理師應休天數已自動縮減:\n  " + "\n  ".join(_lines))

    # ── 異常偵測
    anomalies: list[str] = []
    SHIFT_NAMES_DETECT = ["D", "E", "N", "OFF"]
    for mi, nurse in enumerate(nurses):
        sched_m = list(schedules.get(nurse["uid"]) or [SHIFT_NAMES_DETECT[_xval(mi, t)] for t in range(n)])
        nm = nurse.get("name") or nurse["uid"]
        prev_m = hist_raw_by_nurse.get(nurse["uid"], ["OFF"] * HISTORY_DAYS)
        combined = prev_m + sched_m
        consec = 0
        for ps in combined:
            # 只有 OFF/半(及離職後「-」)中斷;V/員/喪/病等放假類計入連續(2026-12-24)
            if ps not in REST_CODES and ps not in ("OFF", "-", ""):
                consec += 1
                if consec > max_consec:
                    anomalies.append(f"⚠ {nm}：跨週連續上班超過 {max_consec} 天（含上週）")
                    break
            else:
                consec = 0
    # 新人不計臨床人數（H15）；leader/人數驗證都排除
    leader_indices = [i for i, n in enumerate(nurses) if n.get("level") == "leader" and i not in trainee_set]
    for t in range(n):
        for si, req, sh in [(0, day_d[t], "D"), (1, day_e[t], "E"), (2, day_n[t], "N")]:
            if req == 0:
                continue
            if not any(solver.value(b[li][t][si]) for li in leader_indices if _level_active_on_day(li, t)):
                anomalies.append(f"⚠ {cycle_dates[t]} {sh}班：無 leader 排班")

    # ── Post-solve 驗證：確認每日臨床人數（不含新人、不含行政班）剛好等於需求
    demand_violations: list[str] = []
    for t in range(n):
        # 排除新人 + 行政班(會/公/書 內部視同 D 但不佔臨床名額,S1 constraint 也是這樣排除)
        actual_d = sum(solver.value(b[m][t][0]) for m in range(M)
                       if m not in trainee_set and (m, t) not in admin_cells)
        actual_e = sum(solver.value(b[m][t][1]) for m in range(M)
                       if m not in trainee_set and (m, t) not in admin_cells)
        actual_n = sum(solver.value(b[m][t][2]) for m in range(M)
                       if m not in trainee_set and (m, t) not in admin_cells)
        if actual_d != day_d[t] or actual_e != day_e[t] or actual_n != day_n[t]:
            demand_violations.append(
                f"⚠ {cycle_dates[t]}：D={actual_d}（需{day_d[t]}）E={actual_e}（需{day_e[t]}）N={actual_n}（需{day_n[t]}）（不含新人／行政班）"
            )
    if demand_violations:
        for v in demand_violations:
            anomalies.append(v)

    # ── 計算格子數（供前端顯示）
    existing_map_keys: set[str] = {
        f"{r['nurse_uid']}_{r['date']}" for r in (existing_res.data or [])
    }
    existing_confirmed: set[str] = {
        f"{r['nurse_uid']}_{r['date']}"
        for r in (existing_res.data or []) if r.get("confirmed")
    }
    new_cells, update_cells = 0, 0
    for nurse_uid, sched in schedules.items():
        for i, shift in enumerate(sched):
            key = f"{nurse_uid}_{cycle_dates[i]}"
            if key in existing_map_keys:
                if overwrite_confirmed or key not in existing_confirmed:
                    update_cells += 1
            else:
                new_cells += 1

    # ── schedules 轉為 {nurse_uid: {date: shift}} 方便前端傳回 commit（含 OFF）
    schedules_dict = {
        uid: {cycle_dates[i]: s for i, s in enumerate(sched)}
        for uid, sched in schedules.items()
    }

    # ── 需求人數偏差警告（預填/確認格造成無法剛好滿足需求）
    _SNAMES = ["D", "E", "N"]
    for t, si, short, over in demand_dev_vars:
        sv, ov = solver.value(short), solver.value(over)
        if sv > 0 or ov > 0:
            req = [day_d[t], day_e[t], day_n[t]][si]
            actual = req - sv + ov
            prefill_conflicts.append(
                f"【人數偏差】{cycle_dates[t]} {_SNAMES[si]}班排定 {actual} 人（需求 {req} 人），受預填/已確認班表限制"
            )

    # ── 版本比較指標：多餘換班（扣掉必要換班）、孤立上班日、最大比例偏差
    _work_set = {"D", "E", "N"}
    _admin_set = set(ADMIN_SHIFTS)
    _attr_of = {nz["uid"]: (nz.get("attr") or "輪班DEN") for nz in nurses}
    _halftime_of = {nz["uid"]: nz.get("halftime", False) for nz in nurses}
    _name_of = {nz["uid"]: nz.get("name") or nz["uid"] for nz in nurses}
    # 每人 pq(person_quality)= 該人所有軟 penalty 加總,只計全職
    # 對齊 solver:除 ISO 外全部乘 SWITCH_MULT(smooth 版加乘)
    # Bug 1 修正:對齊 model,LONG/MID 不乘 SWITCH_MULT。SEG 保留乘(減段數 = 更順)
    _pq_pens = {
        "SEG": int(pen("SEGMENT_PENALTY", 5000) * SWITCH_MULT),
        "ULTRA": int(pen("ULTRA_SHORT_BLOCK_PENALTY", 3000) * SWITCH_MULT),
        "SHORT": int(pen("SHORT_BLOCK_PENALTY", 800) * SWITCH_MULT),
        "MID": pen("MID_BLOCK_REWARD", 1500),           # 不乘 MULT(對齊 model)
        "LONG": pen("LONG_BLOCK_PENALTY", 800),         # 不乘 MULT(對齊 model)
        "ISO": pen("ISOLATED_WORK_PENALTY", 750),
        "EXCESS": int(pen("EXCESS_SWITCH_PENALTY", 1500) * SWITCH_MULT),
        "DIRECT": int(pen("DIRECT_SWITCH_PENALTY", 5000) * SWITCH_MULT),
        "REV": int(pen("REVERSE_SWITCH_PENALTY", 450) * SWITCH_MULT),
    }
    person_quality: dict = {}
    metric_switches = 0   # 總換班（保留供參考）
    metric_excess = 0     # 多餘換班 = 總換班 − 必要換班數（每人加總）
    metric_direct = 0     # 沒休就換 = 前一天上班、隔天直接換另一種班(中間沒休);含上月最後一天→本期第一天
    metric_isolated = 0
    metric_max_dev = 0
    metric_blocks = 0     # 工作塊數 = 每人連續同班的段數加總（有工作日時 = sw + 1；越少越順）
    for uid, sched in schedules.items():
        # 離職者:只統計 eff_days 內(切短 sched)
        _dep_m = dep_info.get(uid)
        if _dep_m:
            sched = sched[:_dep_m["eff_days"]]
        # 序列:D/E/N 保留、行政視同 D、其他(OFF/半/LA)標 X
        _seq = ['D' if s in _admin_set else (s if s in _work_set else 'X') for s in sched]
        work_seq = [s for s in _seq if s != 'X']
        sw = sum(1 for a2, b2 in zip(work_seq, work_seq[1:]) if a2 != b2)
        metric_switches += sw
        if work_seq:
            metric_blocks += sw + 1   # 連續同班段數 = 切換數 + 1
        _kinds = SHIFT_ALLOWED.get(_attr_of.get(uid, "輪班DEN"), list(_work_set))
        _ntypes = len([c for c in _kinds if c in _work_set])
        metric_excess += max(0, sw - max(0, _ntypes - 1))   # 扣掉必要換班數
        _hist_last = (hist_raw_by_nurse.get(uid) or ["OFF"])[-1]
        _hl = 'D' if _hist_last in _admin_set else (_hist_last if _hist_last in _work_set else 'X')
        metric_direct += sum(1 for a2, b2 in zip([_hl] + _seq, _seq) if a2 != 'X' and b2 != 'X' and a2 != b2)
        # 孤立日:與 solver 一致。t=0 用上月最後一天判(hist OFF 才算孤立),t=n-1 不算
        _prev_tail_seq = hist_raw_by_nurse.get(uid, ["OFF"] * HISTORY_DAYS)
        _prev_tail_off = _prev_tail_seq[-1] in REST_CODES or _prev_tail_seq[-1] in LEAVE_ADJUST or _prev_tail_seq[-1] == "OFF"
        if len(_seq) >= 2 and _prev_tail_off and _seq[0] != 'X' and _seq[1] == 'X':
            metric_isolated += 1
        for i in range(1, len(_seq) - 1):
            if _seq[i] != 'X' and _seq[i-1] == 'X' and _seq[i+1] == 'X':
                metric_isolated += 1
        # ── 每人 pq(全職才算)
        if not _halftime_of.get(uid, False):
            # 段數(OFF/LA 穿透)
            _seg = {'D':0,'E':0,'N':0}
            if work_seq:
                _seg[work_seq[0]] += 1
                for _i in range(1, len(work_seq)):
                    if work_seq[_i] != work_seq[_i-1]:
                        _seg[work_seq[_i]] += 1
            _seg_over = sum(max(0, _seg[s]-1) for s in 'DEN')
            # 塊(OFF 就斷)
            _blocks = []
            _ii = 0; _ln = len(_seq)
            while _ii < _ln:
                if _seq[_ii] != 'X':
                    _jj = _ii
                    while _jj < _ln and _seq[_jj] == _seq[_ii]:
                        _jj += 1
                    _blocks.append(_jj - _ii)
                    _ii = _jj
                else:
                    _ii += 1
            _l1 = sum(1 for _l in _blocks if _l == 1)
            _l2 = sum(1 for _l in _blocks if _l == 2)
            _l34 = sum(1 for _l in _blocks if 3 <= _l <= 4)
            _l5 = sum(1 for _l in _blocks if _l >= 5)
            # 孤立日:t=0 要看上月最後一天(OFF 才算),t=n-1 保守不算
            _iso_cnt = sum(1 for _i in range(1, _ln-1) if _seq[_i] != 'X' and _seq[_i-1] == 'X' and _seq[_i+1] == 'X')
            if _ln >= 2 and _prev_tail_off and _seq[0] != 'X' and _seq[1] == 'X':
                _iso_cnt += 1
            _sw_cnt = 0; _rev_cnt = 0
            _REV = {('E','D'),('N','E'),('N','D')}
            for _k in range(1, len(work_seq)):
                if work_seq[_k] != work_seq[_k-1]:
                    _sw_cnt += 1
                    if (work_seq[_k-1], work_seq[_k]) in _REV:
                        _rev_cnt += 1
            # DIRECT switch:相鄰工作日切換,無 OFF 隔(對齊 solver R 邏輯)
            _direct_cnt = 0
            for _i in range(len(_seq) - 1):
                if _seq[_i] != 'X' and _seq[_i+1] != 'X' and _seq[_i] != _seq[_i+1]:
                    _direct_cnt += 1
            # EXCESS 扣掉必要換班數(對齊 solver excess = max(0, sw - min_sw))
            _min_sw = max(0, _ntypes - 1)
            _excess_sw = max(0, _sw_cnt - _min_sw)
            _pq = (_seg_over * _pq_pens['SEG']
                   + _l1 * _pq_pens['ULTRA'] + _l2 * _pq_pens['SHORT']
                   - _l34 * _pq_pens['MID'] + _l5 * _pq_pens['LONG']
                   + _iso_cnt * _pq_pens['ISO']
                   + _excess_sw * _pq_pens['EXCESS']
                   + _direct_cnt * _pq_pens['DIRECT']
                   + _rev_cnt * _pq_pens['REV'])
            person_quality[_name_of.get(uid, uid)] = _pq
    for m2, nurse2 in enumerate(nurses):
        attr2 = nurse2.get("attr") or "輪班DEN"
        if not attr2.startswith("輪班") or attr2 == "輪班":
            continue
        sched2 = schedules.get(nurse2["uid"], [])
        cnt = {s: sched2.count(s) for s in ("D", "E", "N")}
        kinds = SHIFT_ALLOWED.get(attr2, [])
        if len(kinds) >= 2:
            vals = [cnt.get(k, 0) for k in kinds]
            metric_max_dev = max(metric_max_dev, max(vals) - min(vals))

    # ── 診斷 log：確認 OFF 數量
    total_off_generated = sum(
        1 for sched in schedules.values() for s in sched if s == "OFF"
    )
    print(f"\n[GENERATE] daily_d={daily_d} daily_e={daily_e} daily_n={daily_n}  nurses={M}  cycle={n}d")
    print(f"[GENERATE] OFF slots in schedules_dict: {total_off_generated}")
    for uid, sched in list(schedules.items())[:3]:  # 印前3位
        off_days_count = sched.count("OFF")
        print(f"[GENERATE]   {uid}: OFF={off_days_count}  sample={sched[:7]}")

    return {
        "message": f"✓ CP-SAT 計算完成（{len(nurses)} 位護理師，新增 {new_cells} 格、更新 {update_cells} 格）",
        "schedules": schedules_dict,
        "cycle_dates": cycle_dates,
        "overwrite_confirmed": overwrite_confirmed,
        "solver_status": solver.status_name(status),
        "nurses": len(nurses), "new_cells": new_cells, "update_cells": update_cells,
        "warnings": warnings,
        "anomalies": anomalies,
        "prefill_warnings": prefill_conflicts,
        "demand_config": {
            "daily_d": daily_d, "daily_e": daily_e, "daily_n": daily_n,
            "special_dates_count": len(special_dates_map),
            "total_work_demand": total_work_demand,
        },
        "profile": profile,
        "metrics": {
            "switches": metric_switches,
            "excess_switches": metric_excess,
            "direct_switches": metric_direct,
            "isolated_days": metric_isolated,
            "max_ratio_dev": metric_max_dev,
            "blocks": metric_blocks,  # 工作塊數(全組加總):越少越順
            "person_quality": person_quality,   # {name: score} 只含全職;供前端顯示每人分數
            # 優先序:snapshot fallback 用主解值 → diag 救援用 None → 正常用 solver.objective_value
            # bound 用主 solve 保留值(縮小問題的 bound 誤導)
            "objective_value": (
                _rescued_objective if _rescued_objective is not None
                else (None if rescued_warning else (solver.objective_value if status in (cp_model.OPTIMAL, cp_model.FEASIBLE) else None))
            ),
            "best_bound": (None if rescued_warning else _main_bound),
            "solver_status": solver.status_name(status),
            "rescued": bool(rescued_warning),
            "solver_wall_time": round(solver.wall_time, 2),
            "used_seed": _used_seed,                             # 前端 cache best seed 用
            "random_search": bool(random_search),
            "multi_seed": _multi_seed_info,
        },
    }


class CommitScheduleBody(BaseModel):
    schedules: dict[str, dict[str, str]]   # {nurse_uid: {date: shift}}
    cycle_dates: list[str]
    overwrite_confirmed: bool = False


@router.post("/schedule/generate_job")
def generate_job(
    overwrite_confirmed: bool = False,
    profile: str = "balanced",
    seed: int = 0,
    random_search: int = 0,
    two_phase: int = 0,
    multi_seed: int = 0,
    body: dict = Body(default={}),
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """方法 2(號碼牌):立刻回 job_id,背景慢慢算(不受 Railway 單一請求約 300 秒上限),前端輪詢結果"""
    _now = _gtime.time()
    for _k in [k for k, v in _JOBS.items() if _now - v.get("created", _now) > 3600]:
        _JOBS.pop(_k, None)
    _jid = uuid.uuid4().hex
    _job = {"status": "queued", "profile": profile, "created": _now, "owner": current_user.get("sub"),
            "cancel": False, "solver": None}
    _JOBS[_jid] = _job

    def _run():
        with _JOB_RUN_LOCK:
            if _job["cancel"]:
                _job["status"] = "canceled"
                return
            _job["status"] = "running"
            _job["started"] = _gtime.time()
            _JOB_TLS.job = _job
            try:
                _job["result"] = generate_schedule(
                    overwrite_confirmed=overwrite_confirmed, profile=profile, seed=seed,
                    random_search=random_search, debug_skip="", skip_locks_for="", skip_cells="",
                    two_phase=two_phase, multi_seed=multi_seed, precheck=0, explain=0,
                    solve_budget=-1, body=body or {}, current_user=current_user)
                _job["status"] = "done"
            except HTTPException as _he:
                _job["status"] = "canceled" if _he.status_code == 499 else "error"
                _job["detail"] = _he.detail
            except Exception as _e:
                import traceback; traceback.print_exc()
                _job["status"] = "error"
                _job["detail"] = f"生成時發生錯誤:{_e}"
            finally:
                _JOB_TLS.job = None
                _job["solver"] = None
                _job["finished"] = _gtime.time()

    threading.Thread(target=_run, daemon=True).start()
    return {"job_id": _jid}


@router.get("/schedule/generate_job/{job_id}")
def generate_job_status(job_id: str, current_user: dict = Depends(require_roles("admin", "superadmin", "dual"))):
    _job = _JOBS.get(job_id)
    if not _job:
        raise HTTPException(status_code=404, detail="找不到這個生成工作(可能後端重新啟動過),請重新生成")
    _now = _gtime.time()
    _out = {"status": _job["status"], "profile": _job.get("profile"),
            "elapsed": round(_now - _job.get("started", _now), 1),
            "queued_ahead": sum(1 for v in _JOBS.values() if v["status"] in ("queued", "running")
                                and v.get("created", 0) < _job.get("created", 0))}
    if _job["status"] == "done":
        _out["result"] = _job.get("result")
    elif _job["status"] in ("error", "canceled"):
        _out["detail"] = _job.get("detail")
    return _out


@router.post("/schedule/generate_job/{job_id}/cancel")
def generate_job_cancel(job_id: str, current_user: dict = Depends(require_roles("admin", "superadmin", "dual"))):
    _job = _JOBS.get(job_id)
    if not _job:
        return {"ok": False}
    _job["cancel"] = True
    _s = _job.get("solver")
    if _s is not None:
        try: _s.stop_search()
        except Exception: pass
    return {"ok": True}


@router.get("/schedule/precheck")
def schedule_precheck(current_user: dict = Depends(require_roles("admin", "superadmin", "dual"))):
    """健檢用:只跑預先檢查(不排班),回傳 {critical:[...], warning:[...]}"""
    return generate_schedule(precheck=1, body={}, current_user=current_user)


@router.post("/schedule/commit")
def commit_schedule(
    body: CommitScheduleBody,
    current_user: dict = Depends(require_roles("admin", "superadmin", "dual")),
):
    """將 generate 回傳的 schedules 寫入資料庫"""
    operator_uid = current_user.get("sub")

    # 讀取規則以取得班別定義（用於分類）
    rules_res = supabase.table("rules").select("*").limit(1).execute()
    rules = rules_res.data[0].get("data") or {} if rules_res.data else {}
    shift_defs = rules.get("shifts", {})
    _rest_defs  = shift_defs.get("rest", [])
    _leave_defs = shift_defs.get("off",  [])
    REST_CODES   = {s["code"] for s in _rest_defs  if s.get("code")} or {"OFF", "半"}
    LEAVE_ADJUST = {s["code"] for s in _leave_defs if s.get("code")} or {"V", "員", "喪", "延休", "補休", "調移"}

    all_dates = body.cycle_dates
    if not all_dates:
        raise HTTPException(400, "無排班日期")

    # 讀取現有班別
    start_str, end_str = all_dates[0], all_dates[-1]
    existing_res = supabase.table("shifts").select("nurse_uid, date, shift, confirmed") \
        .gte("date", start_str).lte("date", end_str).execute()
    existing_map: dict[str, bool] = {
        f"{r['nurse_uid']}_{r['date']}": r.get("confirmed", False)
        for r in (existing_res.data or [])
    }
    # 原本是空白的格(列存在但 shift 為空) → 生成後也算「系統生成」,Excel 才不會誤標成人工預填
    _blank_keys = {
        f"{r['nurse_uid']}_{r['date']}" for r in (existing_res.data or []) if not r.get("shift")
    }

    to_insert, to_update = [], []
    generated_keys = []
    skipped_confirmed = 0

    for nurse_uid, date_shifts in body.schedules.items():
        for d_str, shift in date_shifts.items():
            key = f"{nurse_uid}_{d_str}"
            if key in existing_map:
                if not body.overwrite_confirmed and existing_map[key]:
                    skipped_confirmed += 1
                    continue  # 已確認且不覆蓋 → 跳過
                to_update.append({"nurse_uid": nurse_uid, "date": d_str, "shift": shift})
                if key in _blank_keys:
                    generated_keys.append(key)
            else:
                to_insert.append({
                    "code": key, "label": shift,
                    "nurse_uid": nurse_uid, "date": d_str,
                    "shift": shift, "confirmed": False,
                    "updated_by": operator_uid,
                })
                generated_keys.append(key)

    off_insert = sum(1 for r in to_insert if r["shift"] == "OFF")
    off_update = sum(1 for r in to_update if r["shift"] == "OFF")
    print(f"\n[COMMIT] received={sum(len(v) for v in body.schedules.values())} shifts  overwrite={body.overwrite_confirmed}")
    print(f"[COMMIT] to_insert={len(to_insert)} (OFF={off_insert})  to_update={len(to_update)} (OFF={off_update})  skipped_confirmed={skipped_confirmed}")

    if to_insert:
        supabase.table("shifts").insert(to_insert).execute()
    print(f"[COMMIT] insert done  update count={len(to_update)}")
    for row in to_update:
        supabase.table("shifts").update({
            "shift": row["shift"], "confirmed": False,
            "updated_by": operator_uid,
            "updated_at": datetime.utcnow().isoformat(),
        }).eq("nurse_uid", row["nurse_uid"]).eq("date", row["date"]).execute()

    # 儲存生成鍵（供 Excel 匯出區分人工／系統，以及「清除CP-SAT生成內容」使用）
    rules_res2 = supabase.table("rules").select("id", "data").limit(1).execute()
    if rules_res2.data:
        cur_data = rules_res2.data[0].get("data") or {}
        cur_data["last_generated_keys"] = generated_keys
        cur_data["last_generated_at"] = datetime.utcnow().isoformat()
        cur_data["last_generated_range"] = {"start_date": start_str, "end_date": end_str}
        # 完整快照（供「恢復到上次CP-SAT生成的內容」使用）：本次生成的完整班表
        cur_data["last_generated_full"] = body.schedules
        supabase.table("rules").update({"data": cur_data}).eq("id", rules_res2.data[0]["id"]).execute()

    total = len(to_insert) + len(to_update)
    return {
        "message": f"✓ 已匯入 {total} 格（新增 {len(to_insert)}、更新 {len(to_update)}）",
        "inserted": len(to_insert), "updated": len(to_update),
    }

