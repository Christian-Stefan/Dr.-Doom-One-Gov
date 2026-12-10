"""Per-IG Local Metadata Acquisition Store (MVP).

Legal invariant enforced here:
  - One isolated append-only CSV per Institution Gateway (broker/ig_ledgers/<org>_actuals.csv).
  - Records ONLY jobs originating from that IG (controller under GDPR Art. 4(7), 5(2), 30).
  - Processing peers (processors under GDPR Art. 28) retain ZERO records for guest jobs.
  - Content-free metadata only: never stores prompts, answers, or personal data.
"""

from __future__ import annotations

import csv
import threading
from datetime import datetime, timedelta
from pathlib import Path

ORG_IDS = ("gemeenten", "provincie", "ministerie", "uitvoering")
DEFAULT_DIR = Path(__file__).resolve().parent / "ig_ledgers"

COLUMNS = [
    "request_id",
    "origin_org",
    "priority",
    "job_type",
    "data_class",
    "outcome",
    "executed_at",
    "from_time",
    "till_time",
    "duration_s",
    "gpu_s",
    "cost_eur",
    "rule_applied",
]


class IGDataStore:
    def __init__(self, folder: Path = DEFAULT_DIR):
        self.folder = Path(folder)
        self.lock = threading.Lock()
        self.folder.mkdir(parents=True, exist_ok=True)
        for org in ORG_IDS:
            self._ensure_file(org)

    def _file(self, org: str) -> Path:
        return self.folder / f"{org}_actuals.csv"

    def _ensure_file(self, org: str) -> None:
        path = self._file(org)
        if not path.exists() or path.stat().st_size == 0:
            with path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(COLUMNS)

    def record_origin_event(
        self,
        *,
        request_id: str,
        origin_org: str,
        priority: str,
        job_type: str,
        data_class: str | None,
        outcome: str,
        executed_at: str | None,
        duration_s: float,
        gpu_s: float,
        cost_eur: float,
        rule_applied: str,
        sim_hour: float = 10.0,
    ) -> dict | None:
        """Append one content-free actuals row strictly to the originating IG's own CSV."""
        if origin_org not in ORG_IDS:
            return None

        # Anchor from_time -> till_time to the simulated demo hour (10:00 Day / 02:00 Night)
        now = datetime.now()
        base_hour = int(sim_hour) % 24
        start_dt = now.replace(hour=base_hour, microsecond=0)
        end_dt = start_dt + timedelta(seconds=max(0.0, float(duration_s)))

        row = {
            "request_id": request_id,
            "origin_org": origin_org,
            "priority": priority or "interactief",
            "job_type": job_type or "chat",
            "data_class": data_class or "MISSING",
            "outcome": outcome,
            "executed_at": executed_at or "NONE",
            "from_time": start_dt.strftime("%H:%M:%S"),
            "till_time": end_dt.strftime("%H:%M:%S"),
            "duration_s": round(float(duration_s), 3),
            "gpu_s": round(float(gpu_s), 3),
            "cost_eur": round(float(cost_eur), 6),
            "rule_applied": rule_applied,
        }

        with self.lock:
            self._ensure_file(origin_org)
            with self._file(origin_org).open("a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=COLUMNS).writerow(row)
        return row

    def get_records(self, org: str) -> list[dict]:
        if org not in ORG_IDS:
            return []
        with self.lock:
            self._ensure_file(org)
            with self._file(org).open(newline="", encoding="utf-8") as f:
                return list(csv.DictReader(f))

    def counts(self) -> dict[str, int]:
        return {org: len(self.get_records(org)) for org in ORG_IDS}

    def clear_all(self) -> None:
        with self.lock:
            for org in ORG_IDS:
                with self._file(org).open("w", newline="", encoding="utf-8") as f:
                    csv.writer(f).writerow(COLUMNS)


_STORE: IGDataStore | None = None


def get_ig_store() -> IGDataStore:
    global _STORE
    if _STORE is None:
        _STORE = IGDataStore()
    return _STORE