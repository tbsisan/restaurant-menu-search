"""Atomic checkpoint, resume, and JSONL/CSV/summary export for browse discovery."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from menu_capture_storage import (  # noqa: E402
    atomic_json,
    atomic_write,
    capture_lock,
    load_checkpoint,
)
from restaurant_status_reviews import review_for  # noqa: E402

from .models import (
    DiscoveredStore,
    SurfaceTarget,
    grubhub_flower_shop,
    is_hybrid_food_counter_candidate,
    merge_store_records,
    utc_now_iso,
)

SCHEMA_VERSION = 1

CSV_COLUMNS = [
    "platform",
    "store_id",
    "business_id",
    "place_id",
    "brand_name",
    "chain_name",
    "name",
    "store_url",
    "street_address",
    "city",
    "state",
    "postal_code",
    "phone",
    "latitude",
    "longitude",
    "distance_miles",
    "cuisines",
    "description",
    "price_range",
    "rating",
    "rating_count",
    "delivery_available",
    "pickup_available",
    "is_currently_available",
    "next_open_time",
    "next_close_time",
    "delivery_fee_amount",
    "delivery_fee_str",
    "eta_str",
    "image_url",
    "is_restaurant",
    "classification_reason",
    "business_vertical_id",
    "primary_vertical_id",
    "uri_prefix",
    "discovered_via",
    "first_seen_at",
    "last_seen_at",
]


class DiscoveryStorage:
    """Manages atomic checkpointing, raw response receipts, and derived exports."""

    def __init__(
        self,
        *,
        raw_dir: Path,
        derived_dir: Path,
        output_prefix: str,
        platform: str,
        address: str,
        route_id: str,
        save_raw_responses: bool = True,
    ) -> None:
        self.raw_dir = Path(raw_dir).resolve()
        self.derived_dir = Path(derived_dir).resolve()
        self.output_prefix = output_prefix
        self.platform = platform
        self.address = address
        self.route_id = route_id
        self.save_raw_responses = save_raw_responses

        self.lock_path = self.raw_dir / "discovery.lock"
        self.checkpoint_path = self.raw_dir / "checkpoint.json"
        self.responses_dir = self.raw_dir / "responses"
        self.events_log_path = self.raw_dir / "events.jsonl"

        self.state: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "platform": platform,
            "address": address,
            "route_id": route_id,
            "status": "initialized",
            "started_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "egress_check": None,
            "location_result": None,
            "surfaces": [],
            "stores": {},
            "pacing_summary": {},
            "interruption": None,
            "raw_receipts_count": 0,
        }

    def lock(self):
        return capture_lock(self.lock_path)

    def load_or_init(self, *, resume: bool) -> dict[str, Any]:
        existing = load_checkpoint(
            self.checkpoint_path,
            schema_version=SCHEMA_VERSION,
            fields={"platform": str, "address": str, "surfaces": list, "stores": dict},
        )
        if existing is not None and resume:
            if existing["platform"] != self.platform:
                raise ValueError(
                    f"Checkpoint platform mismatch: {existing['platform']!r} != {self.platform!r}"
                )
            self.state = existing
            self.state["route_id"] = self.route_id
            self.state["status"] = "resumed"
            self.state["interruption"] = None
            self.state["updated_at"] = utc_now_iso()
        else:
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            if self.save_raw_responses:
                self.responses_dir.mkdir(parents=True, exist_ok=True)
        return self.state

    def log_event(self, event: dict[str, Any]) -> None:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": utc_now_iso(), **event}, ensure_ascii=False) + "\n"
        with self.events_log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    def save_raw_receipt(
        self, *, url: str, content_type: str, body_bytes: bytes, surface_label: str
    ) -> dict[str, Any] | None:
        if not self.save_raw_responses:
            return None
        self.responses_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(body_bytes).hexdigest()
        ext = ".json" if "json" in content_type.lower() else ".html"
        fname = f"{digest[:16]}{ext}"
        fpath = self.responses_dir / fname
        if not fpath.exists():
            atomic_write(fpath, body_bytes)
        self.state["raw_receipts_count"] = int(self.state.get("raw_receipts_count", 0)) + 1
        return {
            "path": str(fpath),
            "sha256": digest,
            "size": len(body_bytes),
            "url": url[:240],
            "surface": surface_label,
        }

    def _reviewed(self, row):
        """Apply operator classifications without mutating the provider observation."""
        key = f'{self.platform}:{row.get("store_id")}'
        review = review_for(None, row.get("name") or "", [key],
                            street=row.get("street_address"), city=row.get("city"))
        if review and review["status"] == "non_restaurant":
            return dict(row, is_restaurant=False, classification_reason="reviewed_non_restaurant")
        if (self.platform == "grubhub" and row.get("is_restaurant")
                and grubhub_flower_shop(row.get("name") or "", row.get("primary_vertical_ids") or [])):
            return dict(row, classification_reason="review_flower_merchant")
        return row

    def upsert_stores(self, stores: list[DiscoveredStore]) -> tuple[int, int]:
        """Merge stores into checkpoint state. Returns (new_total_stores, new_restaurants)."""
        store_map: dict[str, dict[str, Any]] = self.state["stores"]
        new_total = 0
        new_restaurants = 0
        for st in stores:
            rec = st.to_dict()
            sid = str(rec["store_id"])
            if sid not in store_map:
                store_map[sid] = rec
                new_total += 1
                if self._reviewed(rec).get("is_restaurant"):
                    new_restaurants += 1
            else:
                was_rest = bool(self._reviewed(store_map[sid]).get("is_restaurant"))
                merged = merge_store_records(store_map[sid], rec)
                store_map[sid] = merged
                if not was_rest and self._reviewed(merged).get("is_restaurant"):
                    new_restaurants += 1
        return new_total, new_restaurants

    def merge_discovered_surfaces(self, discovered: list[SurfaceTarget]) -> list[SurfaceTarget]:
        """Merge newly discovered surfaces with any existing resumed surface queue."""
        existing_by_id = {s["surface_id"]: s for s in self.state.get("surfaces", [])}
        ordered: list[dict[str, Any]] = list(self.state.get("surfaces", []))
        for target in discovered:
            if target.surface_id not in existing_by_id:
                d = target.to_dict()
                ordered.append(d)
                existing_by_id[target.surface_id] = d
            else:
                # Refresh dynamic href/url (e.g. fresh cursor on resume) for pending targets.
                ex = existing_by_id[target.surface_id]
                if ex.get("status") in ("pending", "failed", "interrupted"):
                    ex["url"] = target.url
                    ex["href"] = target.href
                    ex["aria_label"] = target.aria_label
        self.state["surfaces"] = ordered
        return [SurfaceTarget.from_dict(s) for s in ordered]

    def update_surface(self, target: SurfaceTarget) -> None:
        surfaces = self.state.get("surfaces", [])
        for i, s in enumerate(surfaces):
            if s["surface_id"] == target.surface_id:
                surfaces[i] = target.to_dict()
                return
        surfaces.append(target.to_dict())

    def counts(self) -> dict[str, int]:
        stores = [self._reviewed(s) for s in self.state["stores"].values()]
        total = len(self.state["stores"])
        restaurants = sum(1 for s in stores if s.get("is_restaurant"))
        with_coords = sum(
            1
            for s in stores
            if s.get("is_restaurant") and s.get("latitude") is not None and s.get("longitude") is not None
        )
        hybrid_candidates = sum(1 for s in stores if is_hybrid_food_counter_candidate(s))
        return {
            "total_stores": total,
            "restaurants": restaurants,
            "non_restaurants": total - restaurants,
            "restaurants_with_coords": with_coords,
            "hybrid_food_counter_candidates": hybrid_candidates,
        }

    def save_checkpoint(self, *, pacing_summary: dict[str, Any] | None = None) -> dict[str, Any]:
        self.state["updated_at"] = utc_now_iso()
        if pacing_summary is not None:
            self.state["pacing_summary"] = pacing_summary
        return atomic_json(self.checkpoint_path, self.state)

    def export_derived(self) -> dict[str, str]:
        """Write deduplicated restaurants JSONL/CSV, all-stores JSONL, and summary JSON."""
        self.derived_dir.mkdir(parents=True, exist_ok=True)
        all_stores = sorted(
            (
                {**s, "hybrid_food_counter_candidate": is_hybrid_food_counter_candidate(s)}
                for s in map(self._reviewed, self.state["stores"].values())
            ),
            key=lambda s: (not bool(s.get("is_restaurant")), str(s.get("name") or "").lower(), str(s.get("store_id"))),
        )
        restaurants = [s for s in all_stores if s.get("is_restaurant")]

        rest_jsonl_path = self.derived_dir / f"{self.output_prefix}-restaurants.jsonl"
        all_jsonl_path = self.derived_dir / f"{self.output_prefix}-all-stores.jsonl"
        rest_csv_path = self.derived_dir / f"{self.output_prefix}-restaurants.csv"
        summary_path = self.derived_dir / f"{self.output_prefix}-summary.json"

        rest_jsonl_bytes = "".join(
            json.dumps(s, ensure_ascii=False, allow_nan=False) + "\n" for s in restaurants
        ).encode("utf-8")
        all_jsonl_bytes = "".join(
            json.dumps(s, ensure_ascii=False, allow_nan=False) + "\n" for s in all_stores
        ).encode("utf-8")
        atomic_write(rest_jsonl_path, rest_jsonl_bytes)
        atomic_write(all_jsonl_path, all_jsonl_bytes)

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in restaurants:
            flat = dict(row)
            flat["cuisines"] = "; ".join(row.get("cuisines") or [])
            flat["discovered_via"] = "; ".join(row.get("discovered_via") or [])
            writer.writerow(flat)
        atomic_write(rest_csv_path, buf.getvalue().encode("utf-8"))

        vertical_counts = Counter(
            f"bvid={s.get('business_vertical_id')}|rest={s.get('is_restaurant')}|{s.get('classification_reason')}"
            for s in all_stores
        )
        surface_status_counts = Counter(s.get("status") for s in self.state.get("surfaces", []))
        summary = {
            "schema_version": SCHEMA_VERSION,
            "platform": self.platform,
            "address": self.address,
            "route_id": self.route_id,
            "status": self.state.get("status"),
            "started_at": self.state.get("started_at"),
            "updated_at": self.state.get("updated_at"),
            "egress_check": self.state.get("egress_check"),
            "location_result": self.state.get("location_result"),
            "counts": self.counts(),
            "classification_breakdown": dict(vertical_counts.most_common()),
            "surface_status_counts": dict(surface_status_counts),
            "surfaces": [
                {
                    "surface_id": s.get("surface_id"),
                    "kind": s.get("kind"),
                    "label": s.get("label"),
                    "status": s.get("status"),
                    "skip_reason": s.get("skip_reason"),
                    "new_stores_added": s.get("new_stores_added"),
                    "total_cards_seen": s.get("total_cards_seen"),
                    "api_responses": s.get("api_responses"),
                    "scroll_steps": s.get("scroll_steps"),
                    "error": s.get("error"),
                }
                for s in self.state.get("surfaces", [])
            ],
            "pacing_summary": self.state.get("pacing_summary"),
            "interruption": self.state.get("interruption"),
            "outputs": {
                "restaurants_jsonl": str(rest_jsonl_path),
                "restaurants_csv": str(rest_csv_path),
                "all_stores_jsonl": str(all_jsonl_path),
                "checkpoint_json": str(self.checkpoint_path),
            },
        }
        atomic_json(summary_path, summary)
        return {
            "restaurants_jsonl": str(rest_jsonl_path),
            "restaurants_csv": str(rest_csv_path),
            "all_stores_jsonl": str(all_jsonl_path),
            "summary_json": str(summary_path),
        }
