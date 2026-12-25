"""GitHub Actions 및 CLI 진입점. 구현은 auto_pilot_260508 모듈에 있습니다."""
import os
import random
import sys
import time
from datetime import datetime

from auto_pilot_260508 import load_status, run_pipeline, save_status

if __name__ == "__main__":
    # [일회성] 발행된 글 교정 요청이 있으면 먼저 처리합니다.
    if os.path.exists("post_patch_request.json"):
        print("[OneOff] post_patch_request.json 감지 — 발행된 글 교정을 실행합니다.")
        import patch_post_once
        patch_post_once.main()
        raise SystemExit(0)

    status = load_status()

    if not status.get("enabled"):
        print("[Notice] Automation switch is OFF. Stopping task.")
        raise SystemExit(0)

    # workflow_dispatch(수동 실행 버튼)는 예약 간격(next_run)과 무관하게 즉시 실행합니다.
    is_manual = os.getenv("GITHUB_EVENT_NAME", "") == "workflow_dispatch"
    now = time.time()
    if not is_manual and now < status.get("next_run", 0):
        remaining = int((status["next_run"] - now) / 60)
        print(f"[Wait] Approx. {remaining} minutes left until next run.")
        raise SystemExit(0)

    print(f"[Automation] Trigger: {os.getenv('GITHUB_EVENT_NAME', 'cli')}")

    try:
        success = run_pipeline()
    except Exception as e:
        print(f"[ERROR] Auto Pilot pipeline raised an exception: {type(e).__name__}: {e}")
        sys.exit(1)

    if not success:
        print("[ERROR] Auto Pilot pipeline failed — automation_status.json is not updated.")
        sys.exit(1)

    interval = random.uniform(4 * 3600, 5 * 3600)
    status["last_run"] = time.time()
    status["next_run"] = time.time() + interval
    save_status(status)
    print(
        f"Next Run Scheduled: {datetime.fromtimestamp(status['next_run']).strftime('%Y-%m-%d %H:%M:%S')}"
    )
