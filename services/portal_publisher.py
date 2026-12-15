"""量化戰情總部資料打包、對答案組裝與 GitHub Pages 單次發布模組 (`services/portal_publisher.py`).

SASD v6.2.0 Step 3：
- 本地為唯一事實來源（Single Source of Truth）：一律從 `data/signal_audit.db`、
  `finmind_reports/daily/*`、`finmind_reports/.state/stock_taxonomy.json` 與
  `finmind_reports/.state/manual_stock_ai_queries.json` 全量重建網站資料包。
- 併發防護：以 `finmind_reports/.state/portal_publish.lock` 跨行程互斥鎖搭配
  `github_uploader.sync_portal_batch()` 的 HTTP 422 衝突重試。
- 30 交易日熱資料保留：僅保留最近 30 個交易日的 `data/daily/YYYY-MM-DD.json`，
  遠端過期每日 JSON 自動刪除；`charts/{stock_id}_fund.html` 永久保留不刪除。
- 發布例外絕不中斷 19:00 / 21:30 / 22:00 / `/stock_ai` 主流程。
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from ai_committee_schemas import PLAYBOOK_LABELS as _PLAYBOOK_LABELS
from ai_committee_schemas import format_overnight_contract_conditions
from ai_committee_schemas import sanitize_public_text as _sanitize_public_field
from github_uploader import get_github_pages_base_url, sync_portal_batch
from signal_audit_service import (
    CATEGORY_AVOID,
    CATEGORY_TOP_PICK,
    CATEGORY_WATCHLIST,
    DEFAULT_AUDIT_DB_PATH,
    FILL_PENDING,
    FILL_PULLBACK,
    FILL_SKIPPED,
    FILL_T1,
    FILL_UNFILLED,
    GRADE_REJECT_TRAP,
    OUTCOME_PENDING,
    OUTCOME_STOP,
    OUTCOME_TIME_EXIT,
    OUTCOME_TP1,
    OUTCOME_TP2,
    OUTCOME_UNFILLED,
    STRATEGY_ALIGNMENT_2130,
    STRATEGY_REBOUND_2200,
    SignalAuditStore,
    parse_plan_price,
)

logger = logging.getLogger(__name__)

TAIPEI_TIMEZONE = ZoneInfo("Asia/Taipei")
DEFAULT_RETENTION_TRADING_DAYS = 30
CUSTOM_REPORTS_DIRNAME = "custom_reports"
DEFAULT_CUSTOM_RETENTION_DAYS = 30
DEFAULT_CUSTOM_MAX_RUNS = 50
MANUAL_QUERIES_FILENAME = "manual_stock_ai_queries.json"
LOCK_FILENAME = "portal_publish.lock"
WEB_INDEX_REL_PATH = Path("web") / "index.html"
DEFAULT_LAKE_DB_REL_PATH = Path("data") / "market_lake.sqlite3"
_LIGHT_CODES = (("🔴", "r"), ("🟡", "y"), ("🟢", "g"))

_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_")
_MANUAL_QUERY_STRATEGY_ID = "manual_stock_ai"
_MANUAL_QUERY_CATEGORY = "MANUAL_QUERY"

DEFAULT_STRATEGIES_CATALOG: list[dict[str, str]] = [
    {
        "id": STRATEGY_ALIGNMENT_2130,
        "tab_name": "🔥 右側順勢強勢股",
        "name": "順勢突破",
        "description": "五線多頭排列 ＋ 基本面績優選拔 ＋ 動態作戰低接",
    },
    {
        "id": STRATEGY_REBOUND_2200,
        "tab_name": "🛡️ 型態A長均線反彈",
        "name": "長均線反彈",
        "description": "高點回跌 ≥10% 且 ≥3.5 ATR 回踩 117/189MA 長均線支撐 ＋ W 底右腳 / 止穩錯殺歸因低接",
    },
]

_STRATEGY_META_BY_ID: dict[str, dict[str, str]] = {
    item["id"]: dict(item) for item in DEFAULT_STRATEGIES_CATALOG
}

# 進場方式依作戰劇本分類，分批比例另由各訊號的實際權重呈現。
ENTRY_MODE_LABELS: dict[str, str] = {
    "DIRECT_MARKET_ENTRY": "直接進場（開盤或限價內成交，不等拉回）",
    "SINGLE_SNIPER_PULLBACK": "單點限價低接（只等一個關鍵支撐，不往下攤平）",
    "TWO_TIER_CORE": "兩批分攤進場（兼顧成交率與均價）",
    "THREE_TIER_LADDER": "三批階梯低接（預留拉回空間）",
}
PROMOTION_LOOKBACK_TRADING_DAYS = 10

def _tranche_slots_from_json(raw: object) -> tuple[float | None, float | None, float | None] | None:
    """解析 signal_audit_log.entry_tranches_json 為 (第1批, 第2批, 第3批)；無效回傳 None。"""
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    slots: list[float | None] = [None, None, None]
    found = False
    for idx, tr in enumerate(data[:3], start=1):
        if not isinstance(tr, Mapping):
            continue
        try:
            px = float(tr.get("limit_price_twd") or tr.get("price") or 0.0)
            no = int(tr.get("tranche_no") or idx)
        except (TypeError, ValueError):
            continue
        if px > 0 and 1 <= no <= 3:
            slots[no - 1] = px
            found = True
    return (slots[0], slots[1], slots[2]) if found else None

def wantgoo_url(stock_id: str) -> str:
    return f"https://www.wantgoo.com/stock/{str(stock_id).strip()}/technical-chart"


def war_room_rel_path(stock_id: str) -> str:
    return f"charts/{str(stock_id).strip()}_fund.html"


def _stock_links(stock_id: str) -> dict[str, str]:
    """每檔股票統一僅配置玩股網（唯一外部看盤）＋ 戰情室相對路徑。"""
    return {
        "wantgoo": wantgoo_url(stock_id),
        "war_room": war_room_rel_path(stock_id),
    }


def _safe_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num else None


def _safe_int(value: Any, default: int = 0) -> int:
    num = _safe_float(value)
    return int(round(num)) if num is not None else default


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to parse JSON %s: %s", path, exc)
        return None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


@contextmanager
def _portal_publish_lock(lock_path: Path, *, timeout_seconds: float = 120.0) -> Iterator[None]:
    """跨平台檔案鎖（Linux `fcntl.flock` / Windows `msvcrt.locking`），防止 21:30 與 22:00 併發寫入。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if fh.tell() == 0 and lock_path.stat().st_size == 0:
                fh.write("0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待戰情總部發布鎖逾時：{lock_path}")
                    time.sleep(0.25)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待戰情總部發布鎖逾時：{lock_path}")
                    time.sleep(0.25)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def _sanitize_run_id(raw: object) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw or "").strip()).strip("_.")
    return text[:80]


def save_custom_committee_report(
    payload: Mapping[str, Any],
    *,
    output_root: Path | str = Path("finmind_reports"),
    retention_days: int = DEFAULT_CUSTOM_RETENTION_DAYS,
    max_runs: int = DEFAULT_CUSTOM_MAX_RUNS,
) -> Path:
    """將 `/stock_ai` 自選投委會報告寫入 `finmind_reports/custom_reports/{run_id}.json` 並清理過期紀錄。"""
    root = Path(output_root)
    custom_dir = root / CUSTOM_REPORTS_DIRNAME
    state_dir = root / ".state"
    lock_path = state_dir / LOCK_FILENAME
    now_tw = datetime.now(TAIPEI_TIMEZONE)
    run_id = _sanitize_run_id(payload.get("run_id")) or now_tw.strftime("%Y%m%d_%H%M%S")
    data = dict(payload)
    data["run_id"] = run_id
    data.setdefault("date", now_tw.date().isoformat())
    data.setdefault("created_at", now_tw.strftime("%Y-%m-%d %H:%M:%S"))
    target_path = custom_dir / f"{run_id}.json"

    with _portal_publish_lock(lock_path, timeout_seconds=30.0):
        _atomic_write_json(target_path, data)
        cutoff_date = (now_tw.date() - timedelta(days=max(1, int(retention_days)))).isoformat()
        existing_files = sorted(custom_dir.glob("*.json"), key=lambda p: p.name, reverse=True)
        kept = 0
        for f in existing_files:
            rec = _read_json_file(f)
            dt_str = str((rec or {}).get("date") or "")[:10]
            if not dt_str:
                m_dt = re.match(r"^(\d{4})(\d{2})(\d{2})_", f.stem)
                if m_dt:
                    dt_str = f"{m_dt.group(1)}-{m_dt.group(2)}-{m_dt.group(3)}"
            expired = bool(dt_str and dt_str < cutoff_date)
            if expired or kept >= max(1, int(max_runs)):
                try:
                    f.unlink()
                except OSError:
                    pass
            else:
                kept += 1
    return target_path


def _load_custom_committee_reports(
    output_root: Path,
    *,
    retention_days: int = DEFAULT_CUSTOM_RETENTION_DAYS,
    max_runs: int = DEFAULT_CUSTOM_MAX_RUNS,
) -> list[dict[str, Any]]:
    custom_dir = output_root / CUSTOM_REPORTS_DIRNAME
    if not custom_dir.is_dir():
        return []
    cutoff_date = (datetime.now(TAIPEI_TIMEZONE).date() - timedelta(days=max(1, int(retention_days)))).isoformat()
    loaded: list[dict[str, Any]] = []
    for f in sorted(custom_dir.glob("*.json"), key=lambda p: p.name, reverse=True):
        rec = _read_json_file(f)
        if not rec or not isinstance(rec.get("decision"), Mapping):
            continue
        run_id = _sanitize_run_id(rec.get("run_id") or f.stem)
        if not run_id:
            continue
        dt_str = str(rec.get("date") or "")[:10]
        if dt_str and dt_str < cutoff_date:
            continue
        rec = dict(rec)
        rec["run_id"] = run_id
        loaded.append(rec)
    loaded.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("run_id") or "")), reverse=True)
    return loaded[: max(1, int(max_runs))]


def build_custom_run_portal_payload(
    raw_payload: Mapping[str, Any],
    *,
    taxonomy_lookup: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    """將單次 `/stock_ai` 自選投委會報告轉為戰情總部「自選健診」頁籤所需之公開純淨 JSON。"""
    run_id = _sanitize_run_id(raw_payload.get("run_id")) or "custom"
    dt_str = str(raw_payload.get("date") or datetime.now(TAIPEI_TIMEZONE).date().isoformat())[:10]
    created_at = str(raw_payload.get("created_at") or dt_str)
    online_mode = bool(raw_payload.get("online_mode", False))
    execution_mode_label = "即時模式" if online_mode else "離線批次模式"
    decision = raw_payload.get("decision") if isinstance(raw_payload.get("decision"), Mapping) else {}
    cand_rows = raw_payload.get("candidate_rows") if isinstance(raw_payload.get("candidate_rows"), Mapping) else {}
    s1_map = raw_payload.get("stage1_summaries") if isinstance(raw_payload.get("stage1_summaries"), Mapping) else {}
    audit_map = raw_payload.get("audit") if isinstance(raw_payload.get("audit"), Mapping) else {}

    strat = _build_strategy_from_rec_json(
        _MANUAL_QUERY_STRATEGY_ID,
        raw_payload,
        csv_by_sid=cand_rows,
        audit_by_key={},
        taxonomy_lookup=taxonomy_lookup,
        signal_date=dt_str,
    )

    def _enrich_stage1(item: dict[str, Any], raw_item: Mapping[str, Any] | None = None) -> None:
        sid = str(item.get("stock_id") or "").strip()
        s1 = s1_map.get(sid) if isinstance(s1_map.get(sid), Mapping) else {}
        item["stage1_summary"] = {
            "score": _safe_int(s1.get("score")) if _safe_float(s1.get("score")) is not None else None,
            "verdict": _sanitize_public_field(s1.get("verdict") or ""),
            "highlights": [_sanitize_public_field(x) for x in (s1.get("highlights") or [])[:4] if str(x).strip()],
            "risks": [_sanitize_public_field(x) for x in (s1.get("risks") or [])[:4] if str(x).strip()],
            "hard_warnings": [_sanitize_public_field(x) for x in (s1.get("hard_warnings") or []) if str(x).strip()],
        }
        if raw_item and raw_item.get("red_team_severity"):
            item["red_team_severity"] = str(raw_item.get("red_team_severity") or "")

    raw_watch_by_sid = {
        str(x.get("stock_id") or "").strip(): x
        for x in (decision.get("watchlist") or [])
        if isinstance(x, Mapping)
    }
    raw_avoid_by_sid = {
        str(x.get("stock_id") or "").strip(): x
        for x in (decision.get("avoid") or [])
        if isinstance(x, Mapping)
    }

    for p in strat["top_picks"]:
        _enrich_stage1(p)
        sid = str(p.get("stock_id") or "").strip()
        aud = audit_map.get(sid) if isinstance(audit_map.get(sid), Mapping) else {}
        p["red_team_severity"] = str(aud.get("Red_Team_Severity") or "")
        p["sizing_note"] = _sanitize_public_field(aud.get("Sizing_Note") or "")
        p["rr_tp1"] = _safe_float(aud.get("RR_TP1") or aud.get("Deterministic_RR"))
        p["guard_notes"] = [_sanitize_public_field(g) for g in (aud.get("Guard_Notes") or []) if str(g).strip()]
    for w in strat["watchlist"]:
        _enrich_stage1(w, raw_watch_by_sid.get(str(w.get("stock_id") or "").strip()))
    for a in strat["avoid"]:
        _enrich_stage1(a, raw_avoid_by_sid.get(str(a.get("stock_id") or "").strip()))

    comparison_rows: list[dict[str, Any]] = []
    for p in strat["top_picks"]:
        plan = p.get("predicted_plan") or {}
        tranches = plan.get("tranches") or []
        first_entry = (
            _safe_float(tranches[0].get("price"))
            if tranches and isinstance(tranches[0], Mapping)
            else _safe_float((plan.get("tier1") or {}).get("price"))
        )
        s1 = p.get("stage1_summary") or {}
        comparison_rows.append(
            {
                "stock_id": p["stock_id"],
                "stock_name": p["stock_name"],
                "sector": p["sector"],
                "category": CATEGORY_TOP_PICK,
                "rank": p.get("rank"),
                "score": p.get("score"),
                "fundamental_score": s1.get("score"),
                "execution_playbook": p.get("execution_playbook") or "",
                "execution_playbook_label": p.get("execution_playbook_label") or "",
                "allocation_weight_pct": p.get("allocation_weight_pct"),
                "close": _safe_float(plan.get("close_at_pick")),
                "first_entry_price": first_entry,
                "tp1": _safe_float(plan.get("tp1")),
                "stop_loss": _safe_float(plan.get("stop_loss")),
                "rr_tp1": p.get("rr_tp1"),
                "red_team_severity": p.get("red_team_severity") or "",
                "summary_note": p.get("sizing_note") or (p.get("tactical_type") or ""),
                "hard_warnings": s1.get("hard_warnings") or [],
                "links": p.get("links") or _stock_links(p["stock_id"]),
            }
        )
    for cat_code, bucket in ((CATEGORY_WATCHLIST, strat["watchlist"]), (CATEGORY_AVOID, strat["avoid"])):
        for it in bucket:
            s1 = it.get("stage1_summary") or {}
            comparison_rows.append(
                {
                    "stock_id": it["stock_id"],
                    "stock_name": it["stock_name"],
                    "sector": it["sector"],
                    "category": cat_code,
                    "rank": None,
                    "score": None,
                    "fundamental_score": s1.get("score"),
                    "execution_playbook": "",
                    "execution_playbook_label": "👀 觀察" if cat_code == CATEGORY_WATCHLIST else "⚠️ 避開",
                    "allocation_weight_pct": 0,
                    "close": _safe_float(it.get("close_at_pick")),
                    "first_entry_price": None,
                    "tp1": None,
                    "stop_loss": None,
                    "rr_tp1": None,
                    "red_team_severity": it.get("red_team_severity") or "",
                    "summary_note": str(it.get("reason") or "")[:120],
                    "hard_warnings": s1.get("hard_warnings") or [],
                    "links": it.get("links") or _stock_links(it["stock_id"]),
                }
            )

    stock_ids = [str(s).strip() for s in (raw_payload.get("stock_ids") or []) if str(s).strip()]
    if not stock_ids:
        stock_ids = [str(r["stock_id"]) for r in comparison_rows]
    name_map = {str(r["stock_id"]): str(r["stock_name"]) for r in comparison_rows}
    for sid_k, crow in cand_rows.items():
        if isinstance(crow, Mapping) and str(crow.get("stock_name") or "").strip():
            name_map.setdefault(str(sid_k), str(crow["stock_name"]).strip())
    stock_labels = [
        f"{sid} {name_map[sid]}".strip() if (sid in name_map and name_map[sid] != sid) else sid
        for sid in stock_ids
    ]

    market_regime = raw_payload.get("market_regime") if isinstance(raw_payload.get("market_regime"), Mapping) else None
    market_overview = _extract_market_overview(
        market_regime,
        recommended_exposure_pct=strat.get("recommended_exposure_pct"),
    )

    return {
        "run_id": run_id,
        "date": dt_str,
        "created_at": created_at,
        "execution_mode_label": execution_mode_label,
        "elapsed_seconds": _safe_float(raw_payload.get("elapsed_seconds")),
        "stock_ids": stock_ids,
        "stock_labels": stock_labels,
        "ai_model": strat.get("ai_model") or "",
        "recommended_exposure_pct": strat.get("recommended_exposure_pct"),
        "cross_stock_pk_reasoning": _sanitize_public_field(decision.get("cross_stock_pk_reasoning") or ""),
        "market_comment": _sanitize_public_field(decision.get("market_comment") or ""),
        "market_overview": market_overview,
        "comparison_rows": comparison_rows,
        "top_picks": strat["top_picks"],
        "watchlist": strat["watchlist"],
        "avoid": strat["avoid"],
        "failures": list(raw_payload.get("failures") or []),
    }


def record_and_publish_custom_report(
    payload: Mapping[str, Any],
    *,
    config: Mapping[str, object] | None = None,
    output_root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """寫入本地自選投委會報告並觸發戰情總部發布，回傳該次報告深連結（發布異常不阻斷主流程）。"""
    cfg = config or {}
    root = output_root or Path(str(cfg.get("output_directory") or "finmind_reports"))
    saved_path = save_custom_committee_report(payload, output_root=root)
    run_id = saved_path.stem
    portal_base = get_github_pages_base_url()
    custom_url = f"{portal_base}/?tab=custom&run={run_id}" if portal_base else None
    pub_res = publish_portal_data(
        cfg,
        output_root=root,
        commit_message=f"Update quant portal custom report ({run_id})",
        dry_run=dry_run,
    )
    return {
        "run_id": run_id,
        "saved_path": str(saved_path),
        "custom_report_url": custom_url,
        "publish_result": pub_res,
    }


def _load_manual_queries(state_dir: Path, *, retention_calendar_days: int = 45) -> dict[str, dict[str, Any]]:
    path = state_dir / MANUAL_QUERIES_FILENAME
    raw = _read_json_file(path) or {}
    cutoff = (datetime.now(TAIPEI_TIMEZONE).date() - timedelta(days=retention_calendar_days)).isoformat()
    cleaned: dict[str, dict[str, Any]] = {}
    for sid, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        queries = [
            q
            for q in (entry.get("queries") or [])
            if isinstance(q, dict) and str(q.get("date") or "") >= cutoff
        ]
        if not queries:
            continue
        cleaned[str(sid)] = {
            "stock_name": str(entry.get("stock_name") or sid),
            "sector": str(entry.get("sector") or ""),
            "war_room_url": str(entry.get("war_room_url") or war_room_rel_path(sid)),
            "queries": queries,
        }
    return cleaned


def record_manual_stock_ai_query(
    stock_id: str,
    *,
    stock_name: str = "",
    sector: str = "",
    score: int | float | None = None,
    war_room_url: str | None = None,
    query_date: date | str | None = None,
    output_root: Path | str = Path("finmind_reports"),
) -> None:
    """將 `/stock_ai` 單股查詢紀錄寫入本地索引，供戰情總部 `stock_search_index` 收錄。"""
    sid = str(stock_id).strip()
    if not sid:
        return
    state_dir = Path(output_root) / ".state"
    lock_path = state_dir / LOCK_FILENAME
    dt_str = (
        query_date.isoformat()
        if isinstance(query_date, date)
        else (str(query_date)[:10] if query_date else datetime.now(TAIPEI_TIMEZONE).date().isoformat())
    )
    score_val = _safe_int(score) if _safe_float(score) is not None else None
    try:
        with _portal_publish_lock(lock_path, timeout_seconds=10.0):
            records = _load_manual_queries(state_dir)
            entry = records.get(sid) or {
                "stock_name": stock_name or sid,
                "sector": sector or "",
                "war_room_url": war_room_rel_path(sid),
                "queries": [],
            }
            if stock_name:
                entry["stock_name"] = stock_name
            if sector:
                entry["sector"] = sector
            if war_room_url:
                entry["war_room_url"] = war_room_rel_path(sid)

            existing = [q for q in entry.get("queries", []) if q.get("date") != dt_str]
            existing.append({"date": dt_str, "score": score_val})
            existing.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
            entry["queries"] = existing[:30]
            records[sid] = entry
            _atomic_write_json(state_dir / MANUAL_QUERIES_FILENAME, records)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to record manual /stock_ai query for %s: %s", sid, exc)


def _load_taxonomy_lookup(state_dir: Path, config: Mapping[str, object] | None = None) -> dict[str, dict[str, str]]:
    tax_path_raw = str((config or {}).get("taxonomy_cache_path") or (state_dir / "stock_taxonomy.json"))
    tax_path = Path(tax_path_raw)
    if not tax_path.is_file():
        tax_path = state_dir / "stock_taxonomy.json"
    raw = _read_json_file(tax_path) or {}
    lookup: dict[str, dict[str, str]] = {}
    for sid, val in raw.items():
        if not isinstance(val, dict):
            continue
        lookup[str(sid)] = {
            "stock_name": str(val.get("stock_name") or ""),
            "sector": str(val.get("sub_industry") or val.get("official_industry") or ""),
        }
    return lookup


def _load_csv_rows_by_stock(csv_path: Path) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    if not csv_path.is_file():
        return [], {}
    try:
        df = pd.read_csv(csv_path, dtype={"stock_id": str})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to read CSV %s: %s", csv_path, exc)
        return [], {}
    if df.empty or "stock_id" not in df.columns:
        return [], {}
    rows = df.where(pd.notna(df), None).to_dict("records")
    by_sid = {str(r["stock_id"]).strip(): r for r in rows if r.get("stock_id")}
    return rows, by_sid


def _month_day(value: Any) -> str:
    """`YYYY-MM-DD` 轉 `MM/DD`；無法辨識回傳空字串。"""
    text = str(value or "")[:10]
    return f"{text[5:7]}/{text[8:10]}" if len(text) == 10 else ""


def _build_actual_verification(
    audit_row: Mapping[str, Any] | None,
    *,
    category: str,
    close_at_pick: float | None = None,
    tier1_price: float | None = None,
) -> dict[str, Any]:
    """將 `signal_audit_log` 單列轉為前端好讀的對答案物件與白話徽章。"""
    if not audit_row:
        return {"is_pending": True, "trading_days_elapsed": 0}

    bars_elapsed = _safe_int(audit_row.get("bars_elapsed"), 0)
    if bars_elapsed <= 0:
        return {"is_pending": True, "trading_days_elapsed": 0}

    fill_status = str(audit_row.get("entry_fill_status") or FILL_PENDING)
    outcome_status = str(audit_row.get("outcome_status_10d") or OUTCOME_PENDING)
    filled_tiers = str(audit_row.get("filled_tiers_text") or "").strip()
    eff_entry = _safe_float(audit_row.get("effective_entry_price"))
    period_low = _safe_float(audit_row.get("period_low_price"))
    period_high = _safe_float(audit_row.get("period_high_price"))
    latest_close = _safe_float(audit_row.get("latest_close_price"))
    price_date = _month_day(audit_row.get("latest_price_date"))
    net_ret_10d = _safe_float(audit_row.get("net_return_10d_pct"))
    mfe_pct = _safe_float(audit_row.get("mfe_10d_pct"))
    mae_pct = _safe_float(audit_row.get("mae_10d_pct"))
    is_whipsawed = bool(audit_row.get("is_whipsawed"))
    is_fn_miss = bool(audit_row.get("is_false_negative_miss"))
    close_ref = close_at_pick or _safe_float(audit_row.get("close_t"))
    t1_ref = tier1_price or _safe_float(audit_row.get("tier1_entry_price")) or _safe_float(
        audit_row.get("ideal_buy_zone_high")
    )

    # 1. 買點命中徽章
    if fill_status == FILL_PULLBACK:
        tier_label = filled_tiers or "低接區間"
        eff_txt = f"均價 {eff_entry:.1f}" if eff_entry is not None else ""
        entry_badge = f"✅ 命中{tier_label}" + (f" ({eff_txt})" if eff_txt else "")
    elif fill_status == FILL_T1:
        eff_txt = f"均價 {eff_entry:.1f}" if eff_entry is not None else ""
        entry_badge = "✅ T+1 進場成交" + (f" ({eff_txt})" if eff_txt else "")
    elif fill_status == FILL_UNFILLED:
        if period_low is not None and t1_ref is not None and t1_ref > 0 and period_low > t1_ref:
            gap_pct = (period_low - t1_ref) / t1_ref * 100.0
            entry_badge = f"🏃‍♂️ 差 {gap_pct:.1f}% 未到價踏空"
        else:
            entry_badge = "🏃‍♂️ 5 日內未到價踏空"
    elif fill_status == FILL_SKIPPED:
        entry_badge = "⏭️ 開高逾追價上限略過"
    else:
        low_txt = f"，期間最低 {period_low:.1f}" if period_low is not None else ""
        entry_badge = f"⏳ 模擬掛單未觸發 (第 {bars_elapsed} 日{low_txt})"

    # 2. 目標與停損結果徽章
    cat_upper = category.upper()
    if cat_upper == CATEGORY_AVOID:
        chg_pct = (
            round((latest_close - close_ref) / close_ref * 100.0, 2)
            if (latest_close is not None and close_ref is not None and close_ref > 0)
            else None
        )
        if is_fn_miss:
            mfe_txt = f"最高 +{mfe_pct:.1f}%" if mfe_pct is not None else "大漲 >8%"
            outcome_badge = f"🚨 錯殺飆股 ({mfe_txt})"
        elif chg_pct is not None and chg_pct < 0:
            outcome_badge = f"🛡️ 成功避開下跌 ({chg_pct:+.1f}%)"
        elif chg_pct is not None:
            outcome_badge = f"➖ 觀察走勢 ({chg_pct:+.1f}%)"
        else:
            outcome_badge = f"⏳ 追蹤中 (第 {bars_elapsed} 日)"
    elif outcome_status == OUTCOME_TP2:
        hi_txt = f"最高 {period_high:.1f}，" if period_high is not None else ""
        ret_txt = f"TP1 鎖利 {net_ret_10d:+.2f}%" if net_ret_10d is not None else ""
        outcome_badge = f"🚀 達標 TP2 ({hi_txt}{ret_txt})".rstrip("，)") + ")" if (hi_txt or ret_txt) else "🚀 達標 TP2"
    elif outcome_status == OUTCOME_TP1:
        hi_txt = f"最高 {period_high:.1f}，" if period_high is not None else ""
        ret_txt = f"報酬 {net_ret_10d:+.2f}%" if net_ret_10d is not None else ""
        outcome_badge = f"🏆 達標 TP1 ({hi_txt}{ret_txt})" if (hi_txt or ret_txt) else "🏆 達標 TP1"
    elif outcome_status == OUTCOME_STOP and is_whipsawed:
        outcome_badge = "⚡ 洗盤穿價：破停損後反彈達標"
    elif outcome_status == OUTCOME_STOP:
        ret_txt = f" (報酬 {net_ret_10d:+.2f}%)" if net_ret_10d is not None else ""
        outcome_badge = f"🛑 觸及硬停損{ret_txt}"
    elif outcome_status == OUTCOME_TIME_EXIT:
        ret_txt = f" (報酬 {net_ret_10d:+.2f}%)" if net_ret_10d is not None else ""
        outcome_badge = f"⏱️ 10 日到期結算{ret_txt}"
    elif outcome_status == OUTCOME_UNFILLED:
        if period_high is not None and close_ref is not None and close_ref > 0:
            up_pct = (period_high - close_ref) / close_ref * 100.0
            outcome_badge = f"🏃‍♂️ 未成交 (期間最高 {up_pct:+.1f}%)"
        else:
            outcome_badge = "🏃‍♂️ 未成交"
    else:
        close_label = f"{price_date} 收盤" if price_date else "最近收盤"
        cur_txt = f"，{close_label} {latest_close:.1f}" if latest_close is not None else ""
        if cat_upper == CATEGORY_WATCHLIST:
            state_txt = "觀察追蹤中"
        elif fill_status in (FILL_PULLBACK, FILL_T1):
            state_txt = "模擬持有追蹤中"
        else:
            state_txt = "模擬掛單未觸發"
        outcome_badge = f"⏳ {state_txt} (第 {bars_elapsed} 日{cur_txt})"

    # 3. 抱單舒適度徽章 (MFE / MAE)
    pain_badge = ""
    if mae_pct is not None and fill_status in (FILL_PULLBACK, FILL_T1):
        if mae_pct >= -2.0:
            pain_badge = f"🟢 買點極準 (最大套牢僅 {mae_pct:.1f}%)"
        else:
            mfe_part = f" / 最高浮盈 {mfe_pct:+.1f}%" if mfe_pct is not None else ""
            pain_badge = f"📉 最大套牢 {mae_pct:.1f}%{mfe_part}"

    payload: dict[str, Any] = {
        "is_pending": False,
        "is_settled": outcome_status != OUTCOME_PENDING,
        "trading_days_elapsed": bars_elapsed,
        "latest_close": latest_close,
        "price_date": price_date,
        "period_low": period_low,
        "period_high": period_high,
        "effective_entry_price": eff_entry,
        "entry_fill_status": fill_status,
        "filled_tiers_text": filled_tiers,
        "outcome_status": outcome_status,
        "net_return_10d_pct": round(net_ret_10d, 2) if net_ret_10d is not None else None,
        "entry_result_badge": entry_badge,
        "outcome_badge": outcome_badge,
        "mfe_pct": round(mfe_pct, 2) if mfe_pct is not None else None,
        "mae_pct": round(mae_pct, 2) if mae_pct is not None else None,
        "pain_badge": pain_badge,
        "is_whipsawed": is_whipsawed,
        "is_false_negative_miss": is_fn_miss,
    }
    return payload


def _extract_market_overview(
    market_regime: Mapping[str, Any] | None,
    *,
    recommended_exposure_pct: int | float | None = None,
    us_market_text: str = "",
    prev_regime: tuple[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    regime = market_regime or {}
    light = str(regime.get("light") or "⚪ 尚無大盤資料")
    status = str(regime.get("status") or "").strip()
    if status and status not in light:
        short_status = status.split("（")[0].strip()
        light_display = f"{light} ({short_status})" if short_status else light
    else:
        light_display = light

    exp_val = recommended_exposure_pct
    if exp_val is None:
        raw_exp = regime.get("recommended_max_exposure_pct")
        if isinstance(raw_exp, (int, float)):
            exp_val = int(round(raw_exp))
        elif isinstance(raw_exp, str):
            nums = re.findall(r"\d+", raw_exp)
            if nums:
                exp_val = int(nums[-1])

    return {
        "light": light_display,
        "regime_state": str((regime.get("regime_quota") or {}).get("regime_state") or ""),
        "recommended_exposure_pct": exp_val,
        "summary": str(regime.get("summary") or status or ""),
        "us_market": us_market_text or str(regime.get("us_market") or ""),
        "metrics": _build_market_metrics(regime, prev_regime),
    }


def _build_market_metrics(
    regime: Mapping[str, Any],
    prev_regime: tuple[str, Mapping[str, Any]] | None,
) -> dict[str, Any] | None:
    """大盤環境儀表的結構化數值；缺值一律為 None，前端顯示「資料不足」。"""
    if not regime:
        return None
    close = _safe_float(regime.get("close"))
    margin = regime.get("margin_info")
    margin = margin if isinstance(margin, Mapping) else {}

    prev_date: str | None = None
    change_pct: float | None = None
    if prev_regime is not None and prev_regime[1].get("benchmark") == regime.get("benchmark"):
        prev_close = _safe_float(prev_regime[1].get("close"))
        if close is not None and prev_close:
            prev_date = prev_regime[0]
            change_pct = round((close / prev_close - 1.0) * 100.0, 2)

    return {
        "benchmark": str(regime.get("benchmark") or ""),
        "close": close,
        "change_pct": change_pct,
        "change_base_date": prev_date,
        "ma17": _safe_float(regime.get("MA17")),
        "ma45": _safe_float(regime.get("MA45")),
        "ma117": _safe_float(regime.get("MA117")),
        "ma189": _safe_float(regime.get("MA189")),
        # 燈號判定用的均線方向；舊版大盤檔沒有這兩欄，維持 None 讓前端略過轉燈條件
        "ma17_up": regime.get("ma17_up") if isinstance(regime.get("ma17_up"), bool) else None,
        "ma45_down": regime.get("ma45_down") if isinstance(regime.get("ma45_down"), bool) else None,
        "margin_date": str(margin.get("date") or ""),
        "margin_total_yi": _safe_float(margin.get("total_margin_yi")),
        "margin_chg_1d_yi": _safe_float(margin.get("margin_chg_1d_yi")),
        "margin_chg_5d_yi": _safe_float(margin.get("margin_chg_5d_yi")),
        "margin_regime": str(regime.get("margin_regime") or ""),
        "base_exposure": str(regime.get("recommended_max_exposure_pct") or ""),
    }


def _build_strategy_from_rec_json(
    strategy_id: str,
    rec_payload: Mapping[str, Any],
    *,
    csv_by_sid: Mapping[str, Mapping[str, Any]],
    audit_by_key: Mapping[tuple[str, str, str], Mapping[str, Any]],
    taxonomy_lookup: Mapping[str, Mapping[str, str]],
    signal_date: str,
) -> dict[str, Any]:
    meta = _STRATEGY_META_BY_ID.get(strategy_id) or {
        "id": strategy_id,
        "tab_name": strategy_id,
        "description": "",
    }
    decision = rec_payload.get("decision")
    if not isinstance(decision, Mapping):
        decision = {"top_picks": [], "watchlist": [], "avoid": [], "market_comment": ""}
    audit_map = rec_payload.get("audit") if isinstance(rec_payload.get("audit"), Mapping) else {}

    def _name_sector(sid: str, item: Mapping[str, Any]) -> tuple[str, str]:
        csv_row = csv_by_sid.get(sid) or {}
        tax_row = taxonomy_lookup.get(sid) or {}
        audit_row = audit_by_key.get((signal_date, strategy_id, sid)) or {}
        sname = str(
            item.get("stock_name")
            or csv_row.get("stock_name")
            or audit_row.get("stock_name")
            or tax_row.get("stock_name")
            or sid
        ).strip()
        sector = str(
            item.get("sector")
            or csv_row.get("sub_industry")
            or audit_row.get("sector_name")
            or tax_row.get("sector")
            or csv_row.get("industry_category")
            or ""
        ).strip()
        return sname, sector

    top_picks_out: list[dict[str, Any]] = []
    for idx, pick in enumerate(decision.get("top_picks") or [], start=1):
        if not isinstance(pick, Mapping):
            continue
        sid = str(pick.get("stock_id") or "").strip()
        if not sid:
            continue
        sname, sector = _name_sector(sid, pick)
        csv_row = csv_by_sid.get(sid) or {}
        audit_rec = (
            pick.get("audit")
            if isinstance(pick.get("audit"), Mapping)
            else (audit_map.get(sid) if isinstance(audit_map.get(sid), Mapping) else {})
        ) or {}
        db_row = audit_by_key.get((signal_date, strategy_id, sid))

        close_at_pick = (
            _safe_float((db_row or {}).get("close_t"))
            or _safe_float(csv_row.get("close"))
        )
        t1_text = str(audit_rec.get("Tier1_Entry_Plan") or "").strip()
        t2_text = str(audit_rec.get("Tier2_Entry_Plan") or "").strip()
        t3_text = str(audit_rec.get("Tier3_Entry_Plan") or "").strip()

        t1_price = (
            _safe_float((db_row or {}).get("tier1_entry_price"))
            or _safe_float(audit_rec.get("Tier1_Entry_Price"))
            or parse_plan_price(t1_text, close_ref=close_at_pick)
        )
        t2_price = (
            _safe_float((db_row or {}).get("tier2_entry_price"))
            or _safe_float(audit_rec.get("Tier2_Entry_Price"))
            or parse_plan_price(t2_text, close_ref=close_at_pick)
        )
        t3_price = (
            _safe_float((db_row or {}).get("tier3_entry_price"))
            or _safe_float(audit_rec.get("Tier3_Entry_Price"))
            or parse_plan_price(t3_text, close_ref=close_at_pick)
        )
        chase_limit = (
            _safe_float((db_row or {}).get("chase_limit_price"))
            or parse_plan_price(audit_rec.get("Chase_Limit_Price"), close_ref=close_at_pick)
            or close_at_pick
        )
        tp1 = (
            _safe_float((db_row or {}).get("tp1_price"))
            or parse_plan_price(audit_rec.get("TP1_Target_Or_POC"), close_ref=close_at_pick)
            or parse_plan_price(pick.get("target_price_1"), close_ref=close_at_pick)
        )
        tp2 = (
            _safe_float((db_row or {}).get("tp2_price"))
            or _safe_float(audit_rec.get("TP2_Target_Price"))
            or parse_plan_price(pick.get("target_price_2"), close_ref=close_at_pick)
        )
        if tp1 is not None and tp2 is not None and tp2 <= tp1:
            tp2 = None
        stop_loss = (
            _safe_float((db_row or {}).get("hard_stop_loss"))
            or parse_plan_price(audit_rec.get("Hard_Stop_Loss"), close_ref=close_at_pick, pick="low")
            or parse_plan_price(pick.get("stop_loss_price"), close_ref=close_at_pick, pick="low")
        )
        raw_tranches = audit_rec.get("Entry_Tranches") if isinstance(audit_rec.get("Entry_Tranches"), list) else []
        entry_tranches_out: list[dict[str, Any]] = []
        if raw_tranches:
            for idx_tr, tr in enumerate(raw_tranches[:3], start=1):
                if not isinstance(tr, Mapping):
                    continue
                px_tr = _safe_float(tr.get("limit_price_twd") or tr.get("price"))
                wt_tr = _safe_float(tr.get("weight_pct"))
                if px_tr and px_tr > 0 and wt_tr and wt_tr > 0:
                    entry_tranches_out.append(
                        {
                            "tranche_no": _safe_int(tr.get("tranche_no"), idx_tr),
                            "order_type": str(tr.get("order_type") or "LIMIT_PULLBACK"),
                            "price": px_tr,
                            "weight_pct": round(wt_tr, 1),
                            "text": _sanitize_public_field(tr.get("trigger_rationale") or ""),
                        }
                    )
        if entry_tranches_out:
            # 價位尺規之第 1～3 批一律以 CIO 定稿分批為準（單點策略不顯示不存在之第 2／3 批）
            slot_px: dict[int, float] = {int(tr["tranche_no"]): float(tr["price"]) for tr in entry_tranches_out}
            t1_price, t2_price, t3_price = slot_px.get(1), slot_px.get(2), slot_px.get(3)
            weighted_avg_entry = round(
                sum(tr["price"] * tr["weight_pct"] for tr in entry_tranches_out)
                / sum(tr["weight_pct"] for tr in entry_tranches_out),
                2,
            )
        else:
            tiers_weighted = [
                (w, p)
                for w, p in ((0.30, t1_price), (0.40, t2_price), (0.30, t3_price))
                if p is not None and p > 0
            ]
            weighted_avg_entry = (
                round(sum(w * p for w, p in tiers_weighted) / sum(w for w, _ in tiers_weighted), 2)
                if tiers_weighted
                else close_at_pick
            )

        playbook_code = str(
            audit_rec.get("Execution_Playbook")
            or audit_rec.get("Execution_Tactic")
            or "THREE_TIER_LADDER"
        ).strip()
        playbook_label = _PLAYBOOK_LABELS.get(playbook_code, "")
        committee_debate = _sanitize_public_field(audit_rec.get("Committee_Debate_Summary") or "")

        verdict = str(pick.get("outlook_verdict") or "無資料")
        top_picks_out.append(
            {
                "rank": _safe_int(pick.get("rank"), idx),
                "stock_id": sid,
                "stock_name": sname,
                "sector": sector,
                "score": _safe_int(pick.get("score"), 0),
                "outlook_verdict": verdict,
                "allocation_weight_pct": _safe_float(audit_rec.get("Allocation_Weight_Pct")),
                "tactical_type": str(pick.get("tactical_type") or ""),
                "execution_playbook": playbook_code,
                "execution_playbook_label": playbook_label,
                "links": _stock_links(sid),
                "predicted_plan": {
                    "close_at_pick": close_at_pick,
                    "chase_limit": chase_limit,
                    "weighted_avg_entry": weighted_avg_entry,
                    "tranches": entry_tranches_out,
                    "entry_mode": ENTRY_MODE_LABELS.get(playbook_code, ""),
                    "tier1": {"price": t1_price, "text": _sanitize_public_field(t1_text)},
                    "tier2": {"price": t2_price, "text": _sanitize_public_field(t2_text)},
                    "tier3": {"price": t3_price, "text": _sanitize_public_field(t3_text)},
                    "tp1": tp1,
                    "tp2": tp2,
                    "stop_loss": stop_loss,
                },
                "actual_verification": _build_actual_verification(
                    db_row,
                    category=CATEGORY_TOP_PICK,
                    close_at_pick=close_at_pick,
                    tier1_price=t1_price,
                ),
                "details": {
                    "bull_thesis": _sanitize_public_field(pick.get("bull_thesis") or pick.get("thesis") or ""),
                    "invalidation_rule": _sanitize_public_field(pick.get("bear_case_and_invalidation") or pick.get("risk") or ""),
                    "committee_debate": committee_debate,
                    # 盤中複核包所需之夜間錨點（停損／目標依據、隔夜否決條件）
                    "sl_basis": _sanitize_public_field(audit_rec.get("SL_Basis") or ""),
                    "tp1_basis": _sanitize_public_field(audit_rec.get("TP1_Basis") or ""),
                    "overnight_contract": _sanitize_public_field(
                        format_overnight_contract_conditions(audit_rec.get("Overnight_Sensitivity"))
                    ),
                },
            }
        )

    watchlist_out: list[dict[str, Any]] = []
    for item in decision.get("watchlist") or []:
        if not isinstance(item, Mapping):
            continue
        sid = str(item.get("stock_id") or "").strip()
        if not sid:
            continue
        sname, sector = _name_sector(sid, item)
        csv_row = csv_by_sid.get(sid) or {}
        db_row = audit_by_key.get((signal_date, strategy_id, sid))
        close_at_pick = _safe_float((db_row or {}).get("close_t")) or _safe_float(csv_row.get("close"))
        watchlist_out.append(
            {
                "stock_id": sid,
                "stock_name": sname,
                "sector": sector,
                "reason": _sanitize_public_field(item.get("reason") or ""),
                "close_at_pick": close_at_pick,
                "actual_verification": _build_actual_verification(
                    db_row,
                    category=CATEGORY_WATCHLIST,
                    close_at_pick=close_at_pick,
                ),
                "links": _stock_links(sid),
            }
        )

    avoid_out: list[dict[str, Any]] = []
    for item in decision.get("avoid") or []:
        if not isinstance(item, Mapping):
            continue
        sid = str(item.get("stock_id") or "").strip()
        if not sid:
            continue
        sname, sector = _name_sector(sid, item)
        csv_row = csv_by_sid.get(sid) or {}
        db_row = audit_by_key.get((signal_date, strategy_id, sid))
        close_at_pick = _safe_float((db_row or {}).get("close_t")) or _safe_float(csv_row.get("close"))
        avoid_out.append(
            {
                "stock_id": sid,
                "stock_name": sname,
                "sector": sector,
                "reason": _sanitize_public_field(item.get("reason") or ""),
                "close_at_pick": close_at_pick,
                "actual_verification": _build_actual_verification(
                    db_row,
                    category=CATEGORY_AVOID,
                    close_at_pick=close_at_pick,
                ),
                "links": _stock_links(sid),
            }
        )

    has_fn_miss = any(
        bool((a.get("actual_verification") or {}).get("is_false_negative_miss"))
        for a in avoid_out
    )

    return {
        "id": strategy_id,
        "tab_name": meta["tab_name"],
        "status": "READY",
        "status_badge": "",
        "total_candidates": _safe_int(rec_payload.get("total_signals"), len(csv_by_sid)),
        "analyzed_count": _safe_int(rec_payload.get("analyzed"), 0),
        "ai_model": str(rec_payload.get("portfolio_model_version") or rec_payload.get("portfolio_model") or ""),
        "strategy_comment": str(decision.get("market_comment") or ""),
        "recommended_exposure_pct": decision.get("recommended_total_exposure_pct"),
        "has_false_negative_alert": has_fn_miss,
        "top_picks": top_picks_out,
        "watchlist": watchlist_out,
        "avoid": avoid_out,
        "pending_candidates": [],
    }


def _build_pending_strategy_from_csv(
    strategy_id: str,
    csv_rows: Sequence[Mapping[str, Any]],
    *,
    taxonomy_lookup: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    """19:00 剛掃完（或 22:00 尚未跑 AI）時，先呈現初選清單並標註等待 AI 審計。"""
    meta = _STRATEGY_META_BY_ID.get(strategy_id) or {
        "id": strategy_id,
        "tab_name": strategy_id,
        "description": "",
    }
    wait_label = "⏳ 等待盤後 AI 審計"
    pending_list: list[dict[str, Any]] = []
    for row in csv_rows:
        sid = str(row.get("stock_id") or "").strip()
        if not sid:
            continue
        tax = taxonomy_lookup.get(sid) or {}
        sname = str(row.get("stock_name") or tax.get("stock_name") or sid).strip()
        sector = str(row.get("sub_industry") or tax.get("sector") or row.get("industry_category") or "").strip()
        pending_list.append(
            {
                "stock_id": sid,
                "stock_name": sname,
                "sector": sector,
                "close": _safe_float(row.get("close")),
                "signal": str(row.get("signal") or row.get("rebound_subtype") or ""),
                "vol_status": str(row.get("vol_status") or ""),
                "links": _stock_links(sid),
            }
        )
    return {
        "id": strategy_id,
        "tab_name": meta["tab_name"],
        "status": "PENDING_AI",
        "status_badge": wait_label,
        "total_candidates": len(pending_list),
        "analyzed_count": 0,
        "ai_model": "",
        "strategy_comment": f"{wait_label}：以下為盤後量化初選清單，AI 深度財報與三階低接點位將於排程完成後自動更新。",
        "recommended_exposure_pct": None,
        "has_false_negative_alert": False,
        "top_picks": [],
        "watchlist": [],
        "avoid": [],
        "pending_candidates": pending_list,
    }


def _build_strategy_from_audit_only(
    strategy_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """若本地舊日 recommendations.json 已清理，直接由 `signal_audit.db` 重建對答案清單。"""
    meta = _STRATEGY_META_BY_ID.get(strategy_id) or {
        "id": strategy_id,
        "tab_name": strategy_id,
        "description": "",
    }
    top_picks: list[dict[str, Any]] = []
    watchlist: list[dict[str, Any]] = []
    avoid: list[dict[str, Any]] = []

    for r in rows:
        sid = str(r.get("stock_id") or "").strip()
        if not sid:
            continue
        cat = str(r.get("pick_category") or "").upper()
        if not cat:
            cat = CATEGORY_AVOID if r.get("ai_verdict_grade") == GRADE_REJECT_TRAP else CATEGORY_TOP_PICK
        close_t = _safe_float(r.get("close_t"))
        t1 = _safe_float(r.get("tier1_entry_price")) or _safe_float(r.get("ideal_buy_zone_high"))
        t2 = _safe_float(r.get("tier2_entry_price"))
        t3 = _safe_float(r.get("tier3_entry_price"))
        tr_slots = _tranche_slots_from_json(r.get("entry_tranches_json"))
        if tr_slots is not None:
            t1 = tr_slots[0] or t1
            t2, t3 = tr_slots[1], tr_slots[2]

        if cat == CATEGORY_AVOID:
            avoid.append(
                {
                    "stock_id": sid,
                    "stock_name": str(r.get("stock_name") or sid),
                    "sector": str(r.get("sector_name") or ""),
                    "reason": f"【{r.get('ai_verdict_grade', 'REJECT_TRAP')}】系統審計排除",
                    "close_at_pick": close_t,
                    "actual_verification": _build_actual_verification(r, category=CATEGORY_AVOID, close_at_pick=close_t),
                    "links": _stock_links(sid),
                }
            )
        elif cat == CATEGORY_WATCHLIST:
            watchlist.append(
                {
                    "stock_id": sid,
                    "stock_name": str(r.get("stock_name") or sid),
                    "sector": str(r.get("sector_name") or ""),
                    "reason": "次佳觀察追蹤標的",
                    "close_at_pick": close_t,
                    "actual_verification": _build_actual_verification(r, category=CATEGORY_WATCHLIST, close_at_pick=close_t),
                    "links": _stock_links(sid),
                }
            )
        else:
            tiers_weighted = [
                (w, p) for w, p in ((0.30, t1), (0.40, t2), (0.30, t3)) if p is not None and p > 0
            ]
            w_avg = (
                round(sum(w * p for w, p in tiers_weighted) / sum(w for w, _ in tiers_weighted), 2)
                if tiers_weighted
                else close_t
            )
            top_picks.append(
                {
                    "rank": len(top_picks) + 1,
                    "stock_id": sid,
                    "stock_name": str(r.get("stock_name") or sid),
                    "sector": str(r.get("sector_name") or ""),
                    "score": 0,
                    "outlook_verdict": str(r.get("ai_verdict_grade") or ""),
                    "allocation_weight_pct": None,
                    "tactical_type": str(r.get("execution_strategy_type") or ""),
                    "links": _stock_links(sid),
                    "predicted_plan": {
                        "close_at_pick": close_t,
                        "chase_limit": _safe_float(r.get("chase_limit_price")),
                        "weighted_avg_entry": w_avg,
                        "entry_mode": ENTRY_MODE_LABELS.get(str(r.get("execution_playbook") or ""), ""),
                        "tier1": {"price": t1, "text": f"第1批 ({t1})" if t1 else ""},
                        "tier2": {"price": t2, "text": f"第2批 ({t2})" if t2 else ""},
                        "tier3": {"price": t3, "text": f"第3批 ({t3})" if t3 else ""},
                        "tp1": _safe_float(r.get("tp1_price")),
                        "tp2": _safe_float(r.get("tp2_price")),
                        "stop_loss": _safe_float(r.get("hard_stop_loss")),
                    },
                    "actual_verification": _build_actual_verification(
                        r, category=CATEGORY_TOP_PICK, close_at_pick=close_t, tier1_price=t1
                    ),
                    "details": {"bull_thesis": "", "invalidation_rule": ""},
                }
            )

    return {
        "id": strategy_id,
        "tab_name": meta["tab_name"],
        "status": "READY",
        "status_badge": "",
        "total_candidates": len(rows),
        "analyzed_count": len(rows),
        "ai_model": "",
        "strategy_comment": "",
        "recommended_exposure_pct": None,
        "has_false_negative_alert": any(
            bool((a.get("actual_verification") or {}).get("is_false_negative_miss")) for a in avoid
        ),
        "top_picks": top_picks,
        "watchlist": watchlist,
        "avoid": avoid,
        "pending_candidates": [],
    }


def _settled_trade_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """已成交且已結算的嚴選標的（排除 Avoid / Watchlist）。"""

    def _is_avoid(r: Mapping[str, Any]) -> bool:
        return r.get("ai_verdict_grade") == GRADE_REJECT_TRAP or str(r.get("pick_category") or "").upper() == CATEGORY_AVOID

    def _is_watchlist(r: Mapping[str, Any]) -> bool:
        return str(r.get("pick_category") or "").upper() == CATEGORY_WATCHLIST

    return [
        r
        for r in rows
        if not _is_avoid(r)
        and not _is_watchlist(r)
        and r.get("entry_fill_status") in (FILL_T1, FILL_PULLBACK)
        and r.get("outcome_status_10d") in (OUTCOME_TP1, OUTCOME_TP2, OUTCOME_STOP, OUTCOME_TIME_EXIT)
        and _safe_float(r.get("net_return_10d_pct")) is not None
    ]


def _build_performance_detail(
    rows: Sequence[Mapping[str, Any]],
    benchmark_closes: Mapping[str, float],
) -> dict[str, Any]:
    """近 30 日累計損益曲線（資金均分 N 筆、不複利，依推薦日排序）、最大回撤與平均盈虧比。"""
    by_date: dict[str, list[float]] = defaultdict(list)
    for r in _settled_trade_rows(rows):
        by_date[str(r.get("signal_date") or "")[:10]].append(float(r["net_return_10d_pct"]))
    returns = [v for vals in by_date.values() for v in vals]
    gains = [v for v in returns if v > 0]
    losses = [-v for v in returns if v < 0]

    base_close = next((benchmark_closes[d] for d in sorted(by_date) if d in benchmark_closes), None)
    curve: list[dict[str, Any]] = []
    cum = peak = max_dd = 0.0
    for dt_s in sorted(by_date):
        cum += sum(by_date[dt_s]) / len(returns)
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
        bench = benchmark_closes.get(dt_s)
        curve.append(
            {
                "date": dt_s,
                "cum_return_pct": round(cum, 2),
                "benchmark_pct": round((bench / base_close - 1.0) * 100.0, 2) if bench and base_close else None,
            }
        )
    return {
        "max_drawdown_pct": round(max_dd, 2) if returns else None,
        "payoff_ratio": (
            round((sum(gains) / len(gains)) / (sum(losses) / len(losses)), 2) if gains and losses else None
        ),
        "equity_curve": curve,
    }


def _compute_stats_for_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    def _is_avoid(r: Mapping[str, Any]) -> bool:
        return r.get("ai_verdict_grade") == GRADE_REJECT_TRAP or str(r.get("pick_category") or "").upper() == CATEGORY_AVOID

    settled = _settled_trade_rows(rows)
    returns = [float(r["net_return_10d_pct"]) for r in settled]
    wins = sum(1 for v in returns if v > 0)
    win_rate_pct = round(wins / len(returns) * 100.0, 1) if returns else None
    gains = sum(v for v in returns if v > 0)
    losses = abs(sum(v for v in returns if v < 0))
    if losses > 0:
        pf: float | None = round(gains / losses, 2)
    elif gains > 0:
        pf = 99.0
    else:
        pf = None

    rejects = [r for r in rows if _is_avoid(r) and r.get("outcome_status_10d") != OUTCOME_PENDING]
    fn_rate_pct = (
        round(sum(1 for r in rejects if r.get("is_false_negative_miss")) / len(rejects) * 100.0, 1)
        if rejects
        else None
    )
    whipsaw_count = sum(1 for r in settled if r.get("is_whipsawed"))
    return {
        "settled_trades": len(settled),
        "win_rate_pct": win_rate_pct,
        "profit_factor": pf,
        "false_negative_rate_pct": fn_rate_pct,
        "whipsaw_count": whipsaw_count,
    }


def _build_audit_summary_payload(
    all_audit_rows: Sequence[Mapping[str, Any]],
    *,
    updated_at: str,
) -> dict[str, Any]:
    by_week: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    by_month: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    by_strategy: dict[str, list[Mapping[str, Any]]] = defaultdict(list)

    for r in all_audit_rows:
        dt_str = str(r.get("signal_date") or "")[:10]
        if len(dt_str) == 10:
            try:
                d_obj = date.fromisoformat(dt_str)
                iso_y, iso_w, _ = d_obj.isocalendar()
                by_week[f"{iso_y}-W{iso_w:02d}"].append(r)
                by_month[dt_str[:7]].append(r)
            except ValueError:
                pass
        strat = str(r.get("strategy_id") or STRATEGY_ALIGNMENT_2130)
        by_strategy[strat].append(r)

    return {
        "updated_at": updated_at,
        "overall": _compute_stats_for_rows(all_audit_rows),
        "by_strategy": {
            sid: _compute_stats_for_rows(s_rows) for sid, s_rows in sorted(by_strategy.items())
        },
        "weekly": [
            {"period": wk, **_compute_stats_for_rows(w_rows)}
            for wk, w_rows in sorted(by_week.items(), reverse=True)
        ],
        "monthly": [
            {"period": mo, **_compute_stats_for_rows(m_rows)}
            for mo, m_rows in sorted(by_month.items(), reverse=True)
        ],
    }


def _discover_available_dates(
    daily_dir: Path,
    audit_rows: Sequence[Mapping[str, Any]],
    *,
    retention_trading_days: int,
) -> list[str]:
    dates_set: set[str] = set()
    if daily_dir.is_dir():
        for f in daily_dir.iterdir():
            if not f.is_file():
                continue
            name = f.name
            if not name.endswith(
                (
                    "_market_regime.json",
                    "_alignment_signals.csv",
                    "_ai_recommendations.json",
                    "_rebound_signals.csv",
                    "_rebound_ai_recommendations.json",
                )
            ):
                continue
            m = _DATE_PREFIX_RE.match(name)
            if m:
                dates_set.add(m.group(1))
    for r in audit_rows:
        dt_str = str(r.get("signal_date") or "")[:10]
        if len(dt_str) == 10:
            dates_set.add(dt_str)
    sorted_dates = sorted(dates_set, reverse=True)
    return sorted_dates[: max(1, int(retention_trading_days))]


def _assign_signal_ids(day_payload: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    """訊號編號 `YYYYMMDD-代號`；同日同檔出現在第二個策略時加流水號以維持唯一。"""
    day = str(day_payload.get("date") or "").replace("-", "")
    used: set[str] = set()
    ids: dict[tuple[str, str], str] = {}
    for strategy in day_payload.get("strategies") or []:
        st_id = str(strategy.get("id") or "")
        for bucket in ("top_picks", "watchlist", "avoid"):
            for item in strategy.get(bucket) or []:
                sid = str(item.get("stock_id") or "")
                signal_id = f"{day}-{sid}"
                seq = 2
                while signal_id in used:
                    signal_id = f"{day}-{sid}-{seq}"
                    seq += 1
                used.add(signal_id)
                item["signal_id"] = ids[(st_id, sid)] = signal_id
    return ids


def _mark_promotions(daily_payloads: Mapping[str, Mapping[str, Any]], dates_desc: Sequence[str]) -> None:
    """嚴選標的若在回看期內最近一次上榜是觀察名單，標記 `promoted_from_date`。"""

    def _categories(day: str) -> dict[str, set[str]]:
        found: dict[str, set[str]] = defaultdict(set)
        for strategy in (daily_payloads.get(day) or {}).get("strategies") or []:
            for bucket in ("top_picks", "watchlist", "avoid"):
                for item in strategy.get(bucket) or []:
                    found[str(item.get("stock_id"))].add(bucket)
        return found

    by_day = {day: _categories(day) for day in dates_desc}
    for idx, day in enumerate(dates_desc):
        earlier = dates_desc[idx + 1 : idx + 1 + PROMOTION_LOOKBACK_TRADING_DAYS]
        for strategy in (daily_payloads.get(day) or {}).get("strategies") or []:
            for pick in strategy.get("top_picks") or []:
                sid = str(pick.get("stock_id"))
                for prev in earlier:
                    buckets = by_day[prev].get(sid)
                    if buckets:
                        if "watchlist" in buckets and "top_picks" not in buckets:
                            pick["promoted_from_date"] = prev
                        break


def _build_active_signals(
    rows: Sequence[Mapping[str, Any]],
    *,
    keep_dates: set[str],
    signal_ids: Mapping[tuple[str, str, str], str],
) -> list[dict[str, Any]]:
    """跨日尚未結案的嚴選訊號（模擬持有追蹤中／模擬掛單未觸發），新到舊。"""
    active: list[dict[str, Any]] = []
    for r in rows:
        day = str(r.get("signal_date") or "")[:10]
        if day not in keep_dates:
            continue
        if str(r.get("pick_category") or "").upper() != CATEGORY_TOP_PICK or r.get("ai_verdict_grade") == GRADE_REJECT_TRAP:
            continue
        if str(r.get("outcome_status_10d") or OUTCOME_PENDING) != OUTCOME_PENDING:
            continue
        sid = str(r.get("stock_id") or "").strip()
        st_id = str(r.get("strategy_id") or STRATEGY_ALIGNMENT_2130)
        holding = r.get("entry_fill_status") in (FILL_T1, FILL_PULLBACK)
        slots = _tranche_slots_from_json(r.get("entry_tranches_json"))
        active.append(
            {
                "signal_id": signal_ids.get((day, st_id, sid)) or f"{day.replace('-', '')}-{sid}",
                "signal_date": day,
                "strategy_id": st_id,
                "stock_id": sid,
                "stock_name": str(r.get("stock_name") or sid),
                "status": "HOLDING" if holding else "WAITING",
                "status_label": "模擬持有追蹤中" if holding else "模擬掛單未觸發",
                "entry_price": _safe_float(r.get("effective_entry_price"))
                if holding
                else (slots and slots[0]) or _safe_float(r.get("tier1_entry_price")),
                "stop_loss": _safe_float(r.get("hard_stop_loss")),
                "tp1": _safe_float(r.get("tp1_price")),
                "latest_close": _safe_float(r.get("latest_close_price")),
                "price_date": _month_day(r.get("latest_price_date")),
                "trading_days_elapsed": _safe_int(r.get("bars_elapsed"), 0),
            }
        )
    active.sort(key=lambda x: x["stock_id"])
    active.sort(key=lambda x: x["signal_date"], reverse=True)
    return active


def _load_trading_dates(lake_path: Path, after: str) -> list[str]:
    """本地資料湖中晚於 `after` 的交易日（遞增）；資料湖不存在或無法讀取時回傳空清單。"""
    if not after or not lake_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(lake_path)) as conn:
            rows = conn.execute(
                "SELECT DISTINCT date FROM daily_bars WHERE date > ? ORDER BY date", (after,)
            ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("讀取交易日失敗 (%s): %s", lake_path, exc)
        return []
    return [str(r[0])[:10] for r in rows]


def _next_trading_date(signal_date: str, trading_dates: Sequence[str]) -> tuple[str, bool]:
    """盤後資料適用的下一個交易日。

    回傳 `(日期, 是否推估)`：資料湖已有後續交易日時直接採用；最新一日尚無後續資料，
    以下一個平日推估（未扣除國定假日），由前端標示「預計」。
    """
    idx = bisect_right(trading_dates, signal_date)
    if idx < len(trading_dates):
        return trading_dates[idx], False
    try:
        probe = date.fromisoformat(signal_date) + timedelta(days=1)
    except ValueError:
        return "", True
    while probe.weekday() >= 5:
        probe += timedelta(days=1)
    return probe.isoformat(), True


def build_portal_bundle(
    config: Mapping[str, object] | None = None,
    *,
    as_of: date | None = None,
    output_root: Path | None = None,
    audit_db_path: Path | None = None,
    web_index_path: Path | None = None,
    retention_trading_days: int | None = None,
    us_market_summary: str = "",
) -> dict[str, Any]:
    """從本地檔案與 `signal_audit.db` 全量重建戰情總部 JSON 與靜態資產。"""
    cfg = config or {}
    root = output_root or Path(str(cfg.get("output_directory") or "finmind_reports"))
    daily_dir = root / "daily"
    state_dir = root / ".state"
    db_path = audit_db_path or Path(str(cfg.get("signal_audit_db_path") or DEFAULT_AUDIT_DB_PATH))
    retention = int(
        retention_trading_days
        if retention_trading_days is not None
        else (cfg.get("portal_retention_trading_days") or DEFAULT_RETENTION_TRADING_DAYS)
    )
    now_tw = datetime.now(TAIPEI_TIMEZONE)
    updated_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")
    verified_date_str = (as_of or now_tw.date()).isoformat()

    all_audit_rows: list[dict[str, Any]] = []
    if db_path.is_file():
        all_audit_rows = SignalAuditStore(db_path).fetch_all_rows()

    audit_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    audit_by_date_strat: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in all_audit_rows:
        dt_s = str(row.get("signal_date") or "")[:10]
        st_id = str(row.get("strategy_id") or STRATEGY_ALIGNMENT_2130)
        sid = str(row.get("stock_id") or "").strip()
        if dt_s and sid:
            audit_by_key[(dt_s, st_id, sid)] = row
            audit_by_date_strat[(dt_s, st_id)].append(row)

    keep_dates = _discover_available_dates(
        daily_dir, all_audit_rows, retention_trading_days=retention
    )
    taxonomy_lookup = _load_taxonomy_lookup(state_dir, cfg)
    manual_queries = _load_manual_queries(state_dir)

    lake_path = Path(str(cfg.get("market_lake_db_path") or DEFAULT_LAKE_DB_REL_PATH))
    trading_dates = _load_trading_dates(lake_path, keep_dates[-1] if keep_dates else "")
    date_lights: dict[str, str] = {}

    files_to_publish: dict[str, bytes] = {}
    daily_payloads: dict[str, dict[str, Any]] = {}
    stock_search_index: dict[str, dict[str, Any]] = {}
    benchmark_closes: dict[str, float] = {}
    discovered_strategy_ids: list[str] = [item["id"] for item in DEFAULT_STRATEGIES_CATALOG]

    def _add_search_appearance(
        sid: str,
        *,
        stock_name: str,
        sector: str,
        dt_s: str,
        strategy_id: str,
        category: str,
        rank: int | None = None,
        score: int | None = None,
        run_id: str | None = None,
    ) -> None:
        entry = stock_search_index.get(sid)
        if entry is None:
            entry = {
                "stock_name": stock_name or sid,
                "sector": sector or "",
                "wantgoo_url": wantgoo_url(sid),
                "war_room_url": war_room_rel_path(sid),
                "appearances": [],
            }
            stock_search_index[sid] = entry
        else:
            if stock_name and entry["stock_name"] == sid:
                entry["stock_name"] = stock_name
            if sector and not entry["sector"]:
                entry["sector"] = sector
        app_rec: dict[str, Any] = {
            "date": dt_s,
            "strategy_id": strategy_id,
            "category": category,
            "rank": rank,
            "score": score,
        }
        if run_id:
            app_rec["run_id"] = run_id
        entry["appearances"].append(app_rec)

    for dt_s in keep_dates:
        regime_data = _read_json_file(daily_dir / f"{dt_s}_market_regime.json")
        align_csv_rows, align_csv_by_sid = _load_csv_rows_by_stock(daily_dir / f"{dt_s}_alignment_signals.csv")
        rebound_csv_rows, rebound_csv_by_sid = _load_csv_rows_by_stock(daily_dir / f"{dt_s}_rebound_signals.csv")
        align_rec = _read_json_file(daily_dir / f"{dt_s}_ai_recommendations.json")
        rebound_rec = _read_json_file(daily_dir / f"{dt_s}_rebound_ai_recommendations.json")

        strategies_for_day: list[dict[str, Any]] = []
        rec_exposure_override: int | float | None = None

        # Strategy 1: alignment_2130
        if align_rec is not None and isinstance(align_rec.get("decision"), Mapping):
            st_obj = _build_strategy_from_rec_json(
                STRATEGY_ALIGNMENT_2130,
                align_rec,
                csv_by_sid=align_csv_by_sid,
                audit_by_key=audit_by_key,
                taxonomy_lookup=taxonomy_lookup,
                signal_date=dt_s,
            )
            strategies_for_day.append(st_obj)
            if st_obj.get("recommended_exposure_pct") is not None:
                rec_exposure_override = st_obj["recommended_exposure_pct"]
            if regime_data is None and isinstance(align_rec.get("market_regime"), Mapping):
                regime_data = dict(align_rec["market_regime"])
        elif align_csv_rows:
            strategies_for_day.append(
                _build_pending_strategy_from_csv(
                    STRATEGY_ALIGNMENT_2130, align_csv_rows, taxonomy_lookup=taxonomy_lookup
                )
            )
        elif audit_by_date_strat.get((dt_s, STRATEGY_ALIGNMENT_2130)):
            strategies_for_day.append(
                _build_strategy_from_audit_only(
                    STRATEGY_ALIGNMENT_2130, audit_by_date_strat[(dt_s, STRATEGY_ALIGNMENT_2130)]
                )
            )

        # Strategy 2: rebound_2200
        if rebound_rec is not None and isinstance(rebound_rec.get("decision"), Mapping):
            st_obj = _build_strategy_from_rec_json(
                STRATEGY_REBOUND_2200,
                rebound_rec,
                csv_by_sid=rebound_csv_by_sid,
                audit_by_key=audit_by_key,
                taxonomy_lookup=taxonomy_lookup,
                signal_date=dt_s,
            )
            strategies_for_day.append(st_obj)
            if rec_exposure_override is None and st_obj.get("recommended_exposure_pct") is not None:
                rec_exposure_override = st_obj["recommended_exposure_pct"]
            if regime_data is None and isinstance(rebound_rec.get("market_regime"), Mapping):
                regime_data = dict(rebound_rec["market_regime"])
        elif rebound_csv_rows:
            strategies_for_day.append(
                _build_pending_strategy_from_csv(
                    STRATEGY_REBOUND_2200, rebound_csv_rows, taxonomy_lookup=taxonomy_lookup
                )
            )
        elif audit_by_date_strat.get((dt_s, STRATEGY_REBOUND_2200)):
            strategies_for_day.append(
                _build_strategy_from_audit_only(
                    STRATEGY_REBOUND_2200, audit_by_date_strat[(dt_s, STRATEGY_REBOUND_2200)]
                )
            )

        # 未來擴充策略：若 signal_audit.db 有其他 strategy_id，自動呈現新分頁
        handled_ids = {s["id"] for s in strategies_for_day}
        for (row_dt, row_strat), s_rows in sorted(audit_by_date_strat.items()):
            if row_dt == dt_s and row_strat not in handled_ids:
                strategies_for_day.append(_build_strategy_from_audit_only(row_strat, s_rows))
                if row_strat not in discovered_strategy_ids:
                    discovered_strategy_ids.append(row_strat)

        # 更新個股 30 日搜尋索引
        for st_obj in strategies_for_day:
            st_id = str(st_obj["id"])
            for p in st_obj.get("top_picks") or []:
                _add_search_appearance(
                    str(p["stock_id"]),
                    stock_name=str(p.get("stock_name") or ""),
                    sector=str(p.get("sector") or ""),
                    dt_s=dt_s,
                    strategy_id=st_id,
                    category=CATEGORY_TOP_PICK,
                    rank=p.get("rank"),
                    score=p.get("score"),
                )
            for w in st_obj.get("watchlist") or []:
                _add_search_appearance(
                    str(w["stock_id"]),
                    stock_name=str(w.get("stock_name") or ""),
                    sector=str(w.get("sector") or ""),
                    dt_s=dt_s,
                    strategy_id=st_id,
                    category=CATEGORY_WATCHLIST,
                )
            for a in st_obj.get("avoid") or []:
                _add_search_appearance(
                    str(a["stock_id"]),
                    stock_name=str(a.get("stock_name") or ""),
                    sector=str(a.get("sector") or ""),
                    dt_s=dt_s,
                    strategy_id=st_id,
                    category=CATEGORY_AVOID,
                )
            for c in st_obj.get("pending_candidates") or []:
                _add_search_appearance(
                    str(c["stock_id"]),
                    stock_name=str(c.get("stock_name") or ""),
                    sector=str(c.get("sector") or ""),
                    dt_s=dt_s,
                    strategy_id=st_id,
                    category="PENDING_SCAN",
                )

        # 與前一個收錄交易日比較收盤（keep_dates 由新到舊；最舊一天無前值）
        prev_idx = keep_dates.index(dt_s) + 1
        prev_regime: tuple[str, Mapping[str, Any]] | None = None
        if prev_idx < len(keep_dates):
            prev_data = _read_json_file(daily_dir / f"{keep_dates[prev_idx]}_market_regime.json")
            if prev_data is not None:
                prev_regime = (keep_dates[prev_idx], prev_data)
        if regime_data is not None and regime_data.get("benchmark") == "TAIEX":
            bench_close = _safe_float(regime_data.get("close"))
            if bench_close:
                benchmark_closes[dt_s] = bench_close

        applies_to, applies_estimated = _next_trading_date(dt_s, trading_dates)
        day_payload = {
            "date": dt_s,
            "applies_to_date": applies_to,
            "applies_to_estimated": applies_estimated,
            "last_verified_date": verified_date_str,
            "market_overview": _extract_market_overview(
                regime_data,
                recommended_exposure_pct=rec_exposure_override,
                us_market_text=us_market_summary if dt_s == keep_dates[0] else "",
                prev_regime=prev_regime,
            ),
            "strategies": strategies_for_day,
        }
        daily_payloads[dt_s] = day_payload
        light_text = str(day_payload["market_overview"].get("light") or "")
        light_code = next((code for icon, code in _LIGHT_CODES if icon in light_text), "")
        if light_code:
            date_lights[dt_s] = light_code

    # 跨日欄位（訊號編號、晉升軌跡）需全部日期組裝完才能計算
    signal_ids: dict[tuple[str, str, str], str] = {}
    for dt_s, payload in daily_payloads.items():
        for (st_id, sid), signal_id in _assign_signal_ids(payload).items():
            signal_ids[(dt_s, st_id, sid)] = signal_id
    _mark_promotions(daily_payloads, keep_dates)
    for dt_s, payload in daily_payloads.items():
        files_to_publish[f"data/daily/{dt_s}.json"] = json.dumps(
            payload, ensure_ascii=False, indent=2, default=str
        ).encode("utf-8")

    # 併入近 30 天 `/stock_ai` 自選投委會報告（獨立於每日策略與審計績效）
    custom_raw_reports = _load_custom_committee_reports(root)
    custom_runs_index: list[dict[str, Any]] = []
    keep_custom_run_ids: list[str] = []
    custom_indexed_pairs: set[tuple[str, str]] = set()
    for raw_c in custom_raw_reports:
        c_payload = build_custom_run_portal_payload(raw_c, taxonomy_lookup=taxonomy_lookup)
        c_run_id = str(c_payload["run_id"])
        keep_custom_run_ids.append(c_run_id)
        files_to_publish[f"data/custom/{c_run_id}.json"] = json.dumps(
            c_payload, ensure_ascii=False, indent=2, default=str
        ).encode("utf-8")
        custom_runs_index.append(
            {
                "run_id": c_run_id,
                "date": c_payload["date"],
                "created_at": c_payload["created_at"],
                "execution_mode_label": c_payload["execution_mode_label"],
                "stock_ids": c_payload["stock_ids"],
                "stock_labels": c_payload["stock_labels"],
                "total_count": len(c_payload["comparison_rows"]),
                "top_pick_count": len(c_payload["top_picks"]),
                "watchlist_count": len(c_payload["watchlist"]),
                "avoid_count": len(c_payload["avoid"]),
                "market_light": str((c_payload.get("market_overview") or {}).get("light") or ""),
                "recommended_exposure_pct": c_payload.get("recommended_exposure_pct"),
            }
        )
        for row_c in c_payload["comparison_rows"]:
            sid_c = str(row_c["stock_id"])
            custom_indexed_pairs.add((sid_c, str(c_payload["date"])))
            _add_search_appearance(
                sid_c,
                stock_name=str(row_c.get("stock_name") or sid_c),
                sector=str(row_c.get("sector") or ""),
                dt_s=str(c_payload["date"]),
                strategy_id=_MANUAL_QUERY_STRATEGY_ID,
                category=str(row_c.get("category") or _MANUAL_QUERY_CATEGORY),
                rank=row_c.get("rank"),
                score=row_c.get("score") if row_c.get("score") is not None else row_c.get("fundamental_score"),
                run_id=c_run_id,
            )

    custom_reports_index_payload = {
        "updated_at": updated_at,
        "runs": custom_runs_index,
    }
    files_to_publish["data/custom_reports.json"] = json.dumps(
        custom_reports_index_payload, ensure_ascii=False, indent=2, default=str
    ).encode("utf-8")

    # 併入近 30 天既有 `/stock_ai` 手動查詢紀錄（若當日已有新版自選投委會紀錄則不重複）
    for sid, m_entry in manual_queries.items():
        tax = taxonomy_lookup.get(sid) or {}
        sname = str(m_entry.get("stock_name") or tax.get("stock_name") or sid)
        sector = str(m_entry.get("sector") or tax.get("sector") or "")
        for q in m_entry.get("queries") or []:
            q_dt = str(q.get("date") or "")
            if (sid, q_dt) in custom_indexed_pairs:
                continue
            _add_search_appearance(
                sid,
                stock_name=sname,
                sector=sector,
                dt_s=q_dt,
                strategy_id=_MANUAL_QUERY_STRATEGY_ID,
                category=_MANUAL_QUERY_CATEGORY,
                rank=None,
                score=q.get("score"),
            )

    for entry in stock_search_index.values():
        entry["appearances"].sort(key=lambda x: str(x.get("date") or ""), reverse=True)

    keep_dates_set = set(keep_dates)
    rolling_rows = [r for r in all_audit_rows if str(r.get("signal_date") or "")[:10] in keep_dates_set]
    rolling_stats = _compute_stats_for_rows(rolling_rows)

    strategies_catalog = [
        _STRATEGY_META_BY_ID.get(sid, {"id": sid, "tab_name": sid, "description": ""})
        for sid in discovered_strategy_ids
    ]

    manifest_payload = {
        "updated_at": updated_at,
        "available_dates": keep_dates,
        "date_lights": date_lights,
        "strategies_catalog": strategies_catalog,
        "active_signals": _build_active_signals(
            all_audit_rows, keep_dates=keep_dates_set, signal_ids=signal_ids
        ),
        "rolling_30d_summary": {
            "settled_trades": rolling_stats["settled_trades"],
            "win_rate_pct": rolling_stats["win_rate_pct"],
            "profit_factor": rolling_stats["profit_factor"],
            "false_negative_rate_pct": rolling_stats["false_negative_rate_pct"],
            **_build_performance_detail(rolling_rows, benchmark_closes),
        },
        "stock_search_index": dict(sorted(stock_search_index.items())),
    }
    audit_summary_payload = _build_audit_summary_payload(all_audit_rows, updated_at=updated_at)

    files_to_publish["data/manifest.json"] = json.dumps(
        manifest_payload, ensure_ascii=False, indent=2, default=str
    ).encode("utf-8")
    files_to_publish["data/audit_summary.json"] = json.dumps(
        audit_summary_payload, ensure_ascii=False, indent=2, default=str
    ).encode("utf-8")

    # 若 web/index.html 存在，自動納入批次同步（未變更時由 Blob SHA 比對自動略過）
    resolved_index = web_index_path or (_ROOT / WEB_INDEX_REL_PATH)
    if resolved_index.is_file():
        files_to_publish["index.html"] = resolved_index.read_bytes()
    # 根目錄 robots.txt：禁止搜尋引擎檢索私人加密目錄 /private/ (SASD v6.3.0 §8.3)
    files_to_publish["robots.txt"] = b"User-agent: *\nDisallow: /private/\n"

    return {
        "keep_dates": keep_dates,
        "keep_custom_run_ids": keep_custom_run_ids,
        "manifest": manifest_payload,
        "audit_summary": audit_summary_payload,
        "custom_reports": custom_reports_index_payload,
        "daily_payloads": daily_payloads,
        "files": files_to_publish,
    }


def _write_local_portal_mirror(
    portal_dir: Path,
    files: Mapping[str, bytes],
    keep_dates: set[str],
    keep_custom_run_ids: set[str] | None = None,
) -> None:
    portal_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        target = portal_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(content)
        os.replace(tmp, target)
    local_daily_dir = portal_dir / "data" / "daily"
    if local_daily_dir.is_dir():
        for f in local_daily_dir.glob("*.json"):
            if f.stem not in keep_dates:
                try:
                    f.unlink()
                except OSError:
                    pass
    if keep_custom_run_ids is not None:
        local_custom_dir = portal_dir / "data" / "custom"
        if local_custom_dir.is_dir():
            for f in local_custom_dir.glob("*.json"):
                if f.stem not in keep_custom_run_ids:
                    try:
                        f.unlink()
                    except OSError:
                        pass


def publish_portal_data(
    config: Mapping[str, object] | None = None,
    *,
    as_of: date | None = None,
    output_root: Path | None = None,
    audit_db_path: Path | None = None,
    web_index_path: Path | None = None,
    retention_trading_days: int | None = None,
    us_market_summary: str = "",
    commit_message: str | None = None,
    dry_run: bool = False,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """以本地檔案鎖保護，全量重建戰情總部 JSON 並透過 GitHub Git Trees API 單次發布。"""
    cfg = config or {}
    if not bool(cfg.get("enable_portal_publish", True)):
        return {"skipped": True, "reason": "enable_portal_publish=false"}

    root = output_root or Path(str(cfg.get("output_directory") or "finmind_reports"))
    lock_path = root / ".state" / LOCK_FILENAME
    portal_mirror_dir = root / "portal"
    now_str = (as_of or datetime.now(TAIPEI_TIMEZONE).date()).isoformat()
    resolved_msg = commit_message or f"Update quant portal data ({now_str})"

    try:
        with _portal_publish_lock(lock_path):
            bundle = build_portal_bundle(
                cfg,
                as_of=as_of,
                output_root=root,
                audit_db_path=audit_db_path,
                web_index_path=web_index_path,
                retention_trading_days=retention_trading_days,
                us_market_summary=us_market_summary,
            )
            keep_dates_set = set(bundle["keep_dates"])
            keep_custom_set = set(bundle.get("keep_custom_run_ids") or ())
            _write_local_portal_mirror(
                portal_mirror_dir,
                bundle["files"],
                keep_dates_set,
                keep_custom_run_ids=keep_custom_set,
            )

            if dry_run:
                return {
                    "dry_run": True,
                    "dates_count": len(bundle["keep_dates"]),
                    "custom_runs_count": len(keep_custom_set),
                    "files_count": len(bundle["files"]),
                    "mirror_dir": str(portal_mirror_dir),
                    "portal_url": get_github_pages_base_url(),
                }

            sync_res = sync_portal_batch(
                bundle["files"],
                keep_daily_dates=keep_dates_set,
                keep_custom_run_ids=keep_custom_set,
                commit_message=resolved_msg,
            )
            return {
                "dry_run": False,
                "dates_count": len(bundle["keep_dates"]),
                "mirror_dir": str(portal_mirror_dir),
                **sync_res,
            }
    except Exception as exc:  # noqa: BLE001
        if raise_on_error:
            raise
        logger.warning("戰情總部發布失敗（不影響主流程）：%s", exc)
        print(f"[warn] 戰情總部發布失敗（不影響主流程）：{exc}")
        return {"error": str(exc)}
