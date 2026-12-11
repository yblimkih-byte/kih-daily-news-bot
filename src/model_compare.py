"""
모델 비교 시험 (발송 없음).

같은 시점에 수집한 같은 기사를 여러 모델·사고 수준 설정으로 처리해 결과를 로그로 비교한다.
메시지 발송, 발송 이력 기록, 락 파일 갱신을 하지 않는다.

사용: 수동 실행(workflow_dispatch) 입력 `compare` 에 설정 목록을 넣는다.
    형식: 모델:사고수준:출력토큰한도  (쉼표로 구분, 사고수준·한도는 생략 가능)
    예:   gemini-4-hydrogen:low:32000, gemini-3-flash-preview:medium:32000

비교 시험 동안에는 예비 모델(폴백)을 쓰지 않는다. 각 모델 자체의 응답 여부를 보기 위함.
"""

import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import ai_processor as ap
from naver_news import fetch_recent_news
from sent_history import filter_unseen, load_recent_sent, to_context_entry

PAUSE_BETWEEN_CONFIGS = 20  # 설정 사이 대기(초). 분당 토큰 한도 부담을 줄이기 위함.


def parse_configs(spec: str) -> list[dict]:
    configs = []
    for raw in (spec or "").replace(";", ",").split(","):
        parts = [p.strip() for p in raw.strip().split(":")]
        if not parts or not parts[0]:
            continue
        level = (parts[1] if len(parts) > 1 and parts[1] else ap.GEMINI_THINKING_LEVEL).lower()
        try:
            max_tokens = int(parts[2]) if len(parts) > 2 and parts[2] else ap.MAX_TOKENS
        except ValueError:
            max_tokens = ap.MAX_TOKENS
        configs.append({"model": parts[0], "level": level, "max_tokens": max_tokens})
    return configs


def _label(cfg: dict) -> str:
    return f"{cfg['model']}:{cfg['level']}:{cfg['max_tokens']}"


def _run_stage(fn, articles, ctx) -> tuple[list[dict], str]:
    try:
        return fn(articles, ctx), "ok"
    except Exception as e:  # AIStageError 포함: 다음 설정으로 계속 진행
        return [], f"FAIL({type(e).__name__})"


def _call_summary(calls: list[dict]) -> str:
    if not calls:
        return "호출 없음"
    fails = [c for c in calls if not c.get("ok")]
    last = calls[-1]
    s = f"시도 {len(calls)}회(실패 {len(fails)})"
    if fails:
        codes = sorted({(c.get("error") or "")[:40] for c in fails})
        s += f" 오류={codes}"
    if last.get("ok"):
        s += (f" | finish={last.get('finish')} prompt={last.get('prompt')} "
              f"thoughts={last.get('thoughts')} output={last.get('output')} 응답 {last.get('elapsed')}s")
    return s


def _print_items(label: str, stage: str, items: list[dict]) -> None:
    for it in items:
        who = it.get("main_company") or it.get("sector") or ""
        print(f"[COMPARE][{label}][{stage}] imp={it.get('importance')} {it.get('novelty') or '-':8s} "
              f"{who} | {(it.get('title') or '')[:50]} | {(it.get('summary') or '')[:60]}", flush=True)


def run_compare(spec: str, hours_back: float) -> None:
    configs = parse_configs(spec)
    if not configs:
        print("[COMPARE][FATAL] 비교할 설정이 없습니다. 예: gemini-4-hydrogen:low:32000", flush=True)
        return
    print(f"[COMPARE] 발송 없는 모델 비교 시험. 설정 {len(configs)}개: "
          f"{', '.join(_label(c) for c in configs)}", flush=True)

    articles = fetch_recent_news(hours_back=hours_back)
    articles, dropped = filter_unseen(articles)
    sent_ctx = load_recent_sent()
    n_company = sum(1 for a in articles if a.get("category", "company") == "company")
    print(f"[COMPARE] 입력: 최근 {hours_back}h 기사 {len(articles)}건 (회사 {n_company}, "
          f"업권 {len(articles) - n_company}, 이력 중복 제외 {dropped}건), 발송 이력 {len(sent_ctx)}건", flush=True)

    saved = (ap.GEMINI_MODEL, ap.GEMINI_THINKING_LEVEL, ap.MAX_TOKENS, ap.FALLBACK_MODELS)
    ap.FALLBACK_MODELS = []
    rows = []
    try:
        for i, cfg in enumerate(configs):
            if i:
                time.sleep(PAUSE_BETWEEN_CONFIGS)
            ap.GEMINI_MODEL, ap.GEMINI_THINKING_LEVEL, ap.MAX_TOKENS = cfg["model"], cfg["level"], cfg["max_tokens"]
            label = _label(cfg)
            print(f"\n[COMPARE] ===== {label} =====", flush=True)
            row = {"label": label}
            for stage, fn in (("company", ap.process_daily_news), ("sector", ap.process_sector_news)):
                ap.CALL_LOG.clear()
                ap.STAGE_STATS.clear()
                ctx = sent_ctx if stage == "company" else sent_ctx + [
                    to_context_entry(it, datetime.now(ZoneInfo("Asia/Seoul")).isoformat())
                    for it in row.get("company_items", [])]
                t0 = time.monotonic()
                items, status = _run_stage(fn, articles, ctx)
                row[f"{stage}_items"] = items
                row[stage] = {
                    "status": status,
                    "count": len(items),
                    "total_s": round(time.monotonic() - t0, 1),
                    "calls": _call_summary(list(ap.CALL_LOG)),
                    "repeat": ap.STAGE_STATS.get(f"{stage}_repeat", (0, 0)),
                    "policy": ap.STAGE_STATS.get(f"{stage}_policy"),
                }
                print(f"[COMPARE][{label}][{stage}] {status}, 선정 {len(items)}건, "
                      f"{row[stage]['calls']}", flush=True)
                _print_items(label, stage, items)
            rows.append(row)
    finally:
        ap.GEMINI_MODEL, ap.GEMINI_THINKING_LEVEL, ap.MAX_TOKENS, ap.FALLBACK_MODELS = saved

    print("\n[COMPARE] ===== 요약 =====", flush=True)
    for r in rows:
        for stage in ("company", "sector"):
            s = r[stage]
            rep, unv = s["repeat"]
            print(f"[COMPARE][SUMMARY] {r['label']:40s} {stage:7s} {s['status']:22s} "
                  f"선정 {s['count']:2d}건 | repeat 판정 {rep}건(확인 필요 {unv}) | "
                  f"단계 {s['total_s']}s | {s['calls']}", flush=True)


def maybe_run_from_env() -> bool:
    """COMPARE_CONFIGS 가 있으면 비교 시험을 실행하고 True 반환 (정상 발송 경로는 건너뜀)."""
    spec = os.environ.get("COMPARE_CONFIGS", "").strip()
    if not spec:
        return False
    try:
        hours = float(os.environ.get("COMPARE_HOURS", "").strip() or 6)
    except ValueError:
        hours = 6.0
    run_compare(spec, hours)
    return True
