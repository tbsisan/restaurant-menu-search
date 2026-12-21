"""Probe fixture and regression coverage for the offline ActiveMenus reader."""
import copy
import json
from pathlib import Path
import unittest

from activemenus_contract import SourceError, storefront
from parse_activemenus_menu import parse_catalog, parse_detail, parse_restaurant, source_body

FIXTURES = Path(__file__).parent / "fixtures" / "activemenus"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        target = storefront("https://fivestar.express/glue/express/83622")
        self.restaurant = parse_restaurant(source_body(fixture("restaurant")), target)
        self.contextual = source_body(fixture("contextual"))
        self.ordinary = source_body(fixture("ordinary"))
        self.catalog = parse_catalog(self.contextual, self.ordinary, self.restaurant)

    def detail(self, name, body=None):
        body = source_body(fixture(name)) if body is None else body
        item = self.catalog["items"][f"83622/1972120/{body['menuItemId']}"]
        return parse_detail(body, item, self.restaurant)

    def test_native_parity(self):
        native = fixture("native")
        self.assertEqual(len(self.catalog["items"]), native["ordinary_items"])
        self.assertEqual(len(self.catalog["categories"]), native["ordinary_categories"])
        self.assertEqual(len(self.catalog["popularity"]) + len(self.catalog["items"]), native["display_cards"])
        taco = self.detail("taco")
        self.assertEqual(taco["unresolved_rules"], [])
        self.assertEqual(taco["price_cents"], native["taco"]["base_cents"])
        self.assertEqual(taco["option_groups"][1]["quantity"]["maxAggregate"], 2)
        self.assertTrue(all(not x["source_default"] and x["source_quantity"] == 1
                            for group in taco["option_groups"] for x in group["choices"]))
        botana = self.detail("botana")
        self.assertEqual(botana["unresolved_rules"], [])
        self.assertEqual(botana["price_cents"] + sum(
            max(x["price_delta_cents"] for x in g["choices"]) for g in botana["option_groups"]), 2040)
        self.assertEqual(self.detail("coffee")["option_groups"], [])
        self.assertFalse(native["verified"])

    def test_auth_and_missing_options(self):
        with self.assertRaisesRegex(SourceError, "source_authorization"):
            source_body(fixture("auth-error"))
        coffee = source_body(fixture("coffee"))
        del coffee["menuOptions"]
        with self.assertRaisesRegex(SourceError, "expected_array"):
            self.detail("coffee", coffee)

    def test_broken_references_and_unresolved_rules(self):
        taco = source_body(fixture("taco"))
        broken = copy.deepcopy(taco)
        broken["menuOptions"][0]["menuSubOptions"][0]["parentId"] = "1"
        with self.assertRaisesRegex(SourceError, "broken_option_choice_reference"):
            self.detail("taco", broken)
        taco["menuOptions"][1]["maxSelect"] = "0"
        taco["menuOptions"][1]["menuSubOptions"][0]["menuOptions"] = {"unknown": True}
        self.assertEqual(self.detail("taco", taco)["unresolved_rules"],
                         ["unverified_nested_options", "unverified_selection_or_quantity_rules"])

    def test_popularity_separate_and_hidden_items_retained(self):
        self.contextual["sections"][0]["menuItems"].pop()
        self.contextual["item_count"] -= 1
        changed = parse_catalog(self.contextual, self.ordinary, self.restaurant)
        self.assertEqual(changed["items"], self.catalog["items"])
        ordinary = self.ordinary["sections"][0]["menuItems"][0]
        contextual = self.contextual["sections"][1]["menuItems"][0]
        ordinary["isHidden"] = contextual["isHidden"] = "Y"
        changed = parse_catalog(self.contextual, self.ordinary, self.restaurant)
        item = changed["items"][f"83622/1972120/{ordinary['menuItemId']}"]
        self.assertTrue(item["hidden"])
        self.assertFalse(item["eligible"])


class FulfillmentTests(unittest.TestCase):
    def setUp(self):
        from activemenus_browser import prove_context
        self.prove = prove_context
        self.target = storefront("https://fivestar.express/glue/express/83622")
        self.venue = parse_restaurant(source_body(fixture("restaurant")), self.target)
        self.restaurant = fixture("restaurant")["url"]
        self.menu = fixture("contextual")["url"]
        self.state = {"url":self.target.url,"observed_at":"2026-11-17T05:00:00+00:00",
                      "merchant":self.venue["name"],"address":fixture("native")["address"],
                      "scheduler":False,"fulfillment":fixture("native")["pickup_label"]}

    def verify_context(self, requested=None):
        return self.prove(self.state, self.target, self.restaurant, self.menu,
                          self.venue, "America/Detroit", requested)

    def test_offered_slot_cannot_be_labeled_asap(self):
        with self.assertRaisesRegex(SourceError, "native_asap_unverified"):
            self.verify_context()

    def test_scheduled_time_bound_to_catalog_and_native(self):
        self.restaurant = self.restaurant.replace("/D/", "/L/").replace("time=ASAP", "time=11:30")
        self.menu = self.menu.replace("shift=D", "shift=L") + "&time=11:30"
        slot = "2026-11-17T11:30:00-05:00"
        self.assertEqual(self.verify_context(slot)["pickup_at"], slot)
        with self.assertRaisesRegex(SourceError, "native_scheduled_pickup_unverified"):
            self.verify_context("2026-11-17T11:45:00-05:00")
        self.menu = self.menu.replace("11:30", "11:45")
        with self.assertRaisesRegex(SourceError, "native_scheduled_pickup_unverified"):
            self.verify_context(slot)

    def test_different_vendor_origin_and_duplicate_query_rejected(self):
        from activemenus_browser import source_route
        for url in (self.restaurant.replace("www.fivestar.express", "example.com"),
                    self.restaurant + "&time=11:30"):
            with self.assertRaises(SourceError):
                source_route(url, self.target)


class DiscoveryTests(unittest.TestCase):
    def test_saved_active_menus_evidence_and_foreign_hosts(self):
        from tempfile import TemporaryDirectory
        from orchestrate_activemenus_harvests import discover
        with TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "provider-discovery-test" / "restaurants" / "evidence.json"
            evidence.parent.mkdir(parents=True)
            evidence.write_text(json.dumps({"entry":{"name":"Camino Real Mexican Grill","city":"Wyandotte"},
                "links":[{"platform":"ActiveMenus","url":"https://fivestar.express/glue/express/83622?delivery=true"},
                         {"platform":"Other","url":"https://fivestar.express/glue/express/999"},
                         {"platform":"ActiveMenus","url":"https://not-fivestar.invalid/glue/express/888"}]}))
            targets = discover(None, tmp)
        self.assertEqual([target.ordering_url for target in targets], [
            "https://www.fivestar.express/glue/express/83622?pickup=true"])

    def test_saved_location_cannot_alias_another_address(self):
        from activemenus_contract import match_merchant
        target = storefront("https://fivestar.express/glue/express/83622")
        merchant = parse_restaurant(source_body(fixture("restaurant")), target)
        match_merchant(merchant, "Camino Real Mexican Grill", "Wyandotte", "3851 Fort Street")
        with self.assertRaisesRegex(SourceError, "saved_merchant_identity_mismatch"):
            match_merchant(merchant, "Camino Real Mexican Grill", "Wyandotte", "3861 Fort Street")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, time as dt_time, timedelta, timezone
        from tempfile import TemporaryDirectory
        from zoneinfo import ZoneInfo
        from activemenus_browser import prove_context
        from activemenus_contract import SCHEMA
        from activemenus_lifecycle import batch_progress
        from menu_capture_storage import atomic_json
        from orchestrate_activemenus_harvests import Target
        from scrape_activemenus_menu import save_body
        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.output = Path(self.root.name) / "menu.json"
        now = datetime.now(timezone.utc)
        then = (now - timedelta(minutes=1)).isoformat()
        tz = ZoneInfo("America/Detroit")
        local = now.astimezone(tz)
        slot = datetime.combine(local.date() + timedelta(days=1), dt_time(11, 30), tzinfo=tz)
        self.slot = slot.isoformat()
        self.target = storefront("https://fivestar.express/glue/express/83622")
        self.saved = Target("Camino Real Mexican Grill", "Wyandotte", "3851 Fort Street", self.target.url)
        self.key = "83622/1972120/307448997"
        self.native = {
            "url":self.target.url, "observed_at":then, "merchant":self.saved.name,
            "address":fixture("native")["address"], "scheduler":False,
            "fulfillment":f"Pickup > 11:30 AM, {slot.month}/{slot.day}",
        }

        def timed(name):
            return {**fixture(name), "started_at":then, "finished_at":then}

        restaurant_packet = timed("restaurant")
        restaurant_packet["url"] = restaurant_packet["url"].replace("/D/", "/L/").replace("11/17/2026", slot.strftime("%m/%d/%Y")).replace("time=ASAP", "time=11:30")
        self.venue = parse_restaurant(source_body(restaurant_packet), self.target)
        contextual = timed("contextual")
        contextual["url"] = contextual["url"].replace("shift=D", "shift=L").replace("TUESDAY", slot.strftime("%A").upper()) + "&time=11:30"
        ordinary = timed("ordinary")
        for packet, count_field in ((contextual, "item_count"), (ordinary, "items_count")):
            section = next(section for section in packet["body"]["sections"] if str(section["menuHeadingId"]) == "25630401")
            matches = [item for item in section["menuItems"] if str(item["menuItemId"]) == "307448997"]
            packet["body"]["sections"] = [{**section, "menuItems":matches}]
            packet["body"][count_field] = 1
        self.context = prove_context(self.native, self.target, restaurant_packet["url"], contextual["url"],
                                     self.venue, "America/Detroit", self.slot)
        self.catalog = parse_catalog(source_body(contextual), source_body(ordinary), self.venue)
        self.bookend = {"restaurant":save_body(self.output, restaurant_packet), "ordinary":save_body(self.output, ordinary),
                        "contextual":save_body(self.output, contextual), "before":self.native, "after":self.native}
        source = timed("taco")
        item = self.catalog["items"][self.key]
        self.receipt = {"key":self.key, "context":self.context, "item":item, "source":save_body(self.output, source),
                        "bookend":self.bookend, "value":parse_detail(source_body(source),item,self.venue),
                        "before":self.native, "after":self.native, "egress":{"verified":True}}
        self.scope = {"context":self.context, "last_bookend":self.bookend, "entries":{self.key:self.receipt}}
        batch = batch_progress({"selected_keys":[self.key], "deferred_keys":[]}, [self.key], [self.key])
        self.value = {"schema":SCHEMA, "provider":"activemenus", "run_id":"old", "source_url":self.target.url,
                      "requested_pickup_at":self.slot, "context":self.context, "restaurant":self.venue,
                      "catalog":self.catalog, "initial":self.bookend, "final":self.bookend,
                      "details":{self.key:self.receipt}, "batch":batch, "failures":{},
                      "new_successful_keys":[self.key], "batch_complete":True,
                      "menu_complete":True, "restaurant_complete":False, "runtime_verified":True, "egress":{"verified":True}}
        self.published = atomic_json(self.output, self.value)

    def test_complete_menu_requires_fresh_replayable_scope(self):
        from activemenus_lifecycle import validate_publication
        self.assertEqual(list(validate_publication(self.value, self.target, requested=self.slot)), [self.key])
        with self.assertRaisesRegex(SourceError, "expired_catalog"):
            validate_publication(self.value, self.target, requested=self.slot, age=.0001)
        with self.assertRaisesRegex(SourceError, "scope_unverified"):
            validate_publication(self.value, self.target)

    def test_interrupt_preserves_progress_but_supersedes_success(self):
        from menu_capture_storage import atomic_json
        from orchestrate_activemenus_harvests import metrics
        from scrape_activemenus_menu import paths
        checkpoint, attempts = paths(self.output)
        atomic_json(checkpoint, {"schema_version":1,"source_url":self.target.url,"active_scope":"current",
                                 "scopes":{"current":self.scope}})
        event = {"status":"complete","run_id":"old","source_url":self.target.url,"publication":self.published,
                 "requested_pickup_at":self.slot}
        atomic_json(attempts, event)
        self.assertTrue(metrics(self.output,self.saved,requested=self.slot)["menu_complete"])
        event.update({"status":"failed","run_id":"new","new_successful_keys":[self.key],
                      "failure":{"kind":"interrupted"}})
        atomic_json(attempts, event)
        result = metrics(self.output,self.saved,requested=self.slot)
        self.assertEqual((result["successful"],result["new_successful"],result["failure_kind"]), (1,1,"interrupted"))
        self.assertFalse(result["accepted"])
        self.assertFalse(result["menu_complete"])
        self.assertEqual(metrics(self.output,self.saved,requested=self.slot,age=.0001)["successful"],0)

    def test_queue_deferral_and_success_exclusion(self):
        from activemenus_lifecycle import select_batch
        first = select_batch(["a","b","c"], {}, {}, lambda:["a","b"])
        continued = select_batch(["b","c"], {}, first, lambda:["c"])
        self.assertEqual(continued["deferred_keys"], ["a"])
        self.assertEqual(continued["pending_keys"], ["b"])
        next_ = select_batch(["a","b","c"], {"a","b"}, continued, lambda:["a","c"])
        self.assertEqual(next_["pending_keys"], ["c"])


class AdditionalStorefrontTests(unittest.TestCase):
    def test_pizza_alias_zero_price_and_zero_max_are_distinct(self):
        from activemenus_contract import match_merchant
        target = storefront("https://fivestar.express/glue/express/83635")
        restaurant = parse_restaurant(source_body(fixture("pizza-restaurant")), target)
        match_merchant(restaurant, "PizzaPapalis (Taylor, MI)", "Taylor", "14680 Pardee Road")
        with self.assertRaisesRegex(SourceError, "saved_merchant_identity_mismatch"):
            match_merchant(restaurant, "PizzaPapalis (Detroit, MI)", "Detroit", "14680 Pardee Road")
        catalog = parse_catalog(source_body(fixture("pizza-contextual")), source_body(fixture("pizza-ordinary")), restaurant)
        by_name = {item["name"]:item for item in catalog["items"].values()}
        self.assertEqual([by_name[f"{size} Deep Dish BYO Pizza"]["price_cents"]
                          for size in ("Small","Medium","Large")], [1898,2485,2965])
        self.assertEqual(by_name["Chicken Bacon Ranch Bianca Pizza"]["price_basis"], "option_dependent_zero_base")
        self.assertIsNone(by_name["Chicken Bacon Ranch Bianca Pizza"]["price_cents"])
        self.assertEqual(by_name["Chicken Bacon Ranch Bianca Pizza"]["source_base_price_cents"],0)
        self.assertEqual(by_name["Please include Silverware"]["price_basis"], "unverified_zero_base")
        self.assertIsNone(by_name["Please include Silverware"]["price_cents"])
        detail = parse_detail(source_body(fixture("pizza-byop-detail")), by_name["Small Deep Dish BYO Pizza"], restaurant)
        self.assertEqual(detail["option_groups"][0]["selection"]["maxSelect"],0)
        self.assertEqual(detail["option_groups"][0]["choices"][0]["price_delta_cents"],220)
        self.assertEqual(detail["unresolved_rules"], ["unverified_selection_or_quantity_rules"])

    def test_delivery_only_scheduler_rejects_pickup_banner_before_choosing_time(self):
        from unittest.mock import Mock
        from activemenus_browser import Browser
        from menu_capture_control import Pacing
        client = Mock()
        browser = Browser(client, "tab", storefront("https://fivestar.express/glue/express/83618"), Pacing({}), 1)
        client.evaluate.return_value = {"url":browser.target.url, "cookie":None}
        browser.wait = Mock(side_effect=[
            {"observed_at":"2026-11-19T05:00:00Z", "fulfillment":"Pickup > 10:30, 11/19",
             "resources":[{"start":1}]},
            {"scheduler":True, "day_chips":["Today"], "modes":["Delivery"], "time_label":"Select your delivery time"},
        ])
        with self.assertRaisesRegex(SourceError, "native_scheduler_pickup_unavailable"):
            browser.prepare(None, "America/Detroit")
        self.assertEqual(client.click.call_count, 1)


class FailureClassificationTests(unittest.TestCase):
    def test_source_context_and_proxy_failures_are_distinct(self):
        from camoufox_rest_client import ProxyVerificationError
        from scrape_activemenus_menu import describe
        cases = [
            (SourceError("source_authorization", status=500),"source_auth_error"),
            (SourceError("unsupported_source_schema"),"unsupported_source"),
            (SourceError("native_asap_unverified"),"fulfillment_unverified"),
            (ProxyVerificationError("egress matched direct"),"proxy_verification_error"),
            (SourceError("official_backend_required"),"official_backend_required"),
            (SourceError("official_headed_backend_required"),"official_headed_backend_required"),
            (SourceError("profile_in_use"),"browser_capacity_unavailable"),
        ]
        for error, kind in cases:
            with self.subTest(kind=kind):
                self.assertEqual(describe(error, "detail_get")["kind"], kind)


class ProportionalSamplingAndOverlapTests(unittest.TestCase):
    def _synthetic_catalog(self):
        # 2 sections: large (30 items) and small (6 items), plus 4 popular items
        large = [f"83622/1972120/{100 + i}" for i in range(30)]
        small = [f"83622/1972120/{200 + i}" for i in range(6)]
        items = {
            k: {"id": k.rsplit("/", 1)[1], "name": f"Item {k}", "eligible": True}
            for k in large + small
        }
        return {
            "items": items,
            "contextual_categories": {
                "1": {"name": "Entrees", "items": large},
                "2": {"name": "Drinks", "items": small},
            },
            "popularity": large[:4],
        }

    def test_proportional_fraction_max_per_section_and_finish_tail_5(self):
        from activemenus_lifecycle import plan_detail_pass
        catalog = self._synthetic_catalog()
        eligible = set(catalog["items"])

        # Max-per-section cap respected on large section when plenty remain
        plan = plan_detail_pass(
            catalog, eligible, {},
            target_fraction=0.9, max_per_section=5, seed="cap-check",
        )
        large_keys = set(catalog["contextual_categories"]["1"]["items"])
        small_keys = set(catalog["contextual_categories"]["2"]["items"])
        self.assertLessEqual(len(set(plan["pending_keys"]) & large_keys), 5)
        self.assertLessEqual(len(set(plan["pending_keys"]) & small_keys), 5)
        self.assertEqual(plan["revisit_keys"], [])  # Pass 1 has no prior accepted items

        # Multi-pass proportional sampling with finish_tail=5 absorbs <=5 remaining items cleanly
        accepted = {}
        previous = {}
        passes = 0
        while len(accepted) < len(eligible) and passes < 20:
            passes += 1
            remaining_before = len(eligible) - len(accepted)
            p = plan_detail_pass(
                catalog, eligible, accepted, previous,
                target_fraction=0.38, max_per_section=20, overlap_rate=0.15,
                seed=f"pass-{passes}",
            )
            if remaining_before <= 5:
                # finish_tail=5 must absorb all remaining items in one pass
                self.assertEqual(set(p["pending_keys"]), eligible - set(accepted))
            for k in p["pending_keys"]:
                accepted[k] = {"key": k}
            previous = {k: p["selection"][k] for k in ("selected_keys", "deferred_keys")}
        self.assertEqual(set(accepted), eligible)
        self.assertLessEqual(passes, 8)

        # Direct finish_tail=5 check even when max_per_section=1
        almost_done = {k: {"key": k} for k in list(eligible)[:-5]}
        tail_plan = plan_detail_pass(
            catalog, eligible, almost_done,
            target_fraction=0.1, max_per_section=1, seed="tail-check",
        )
        self.assertEqual(set(tail_plan["pending_keys"]), eligible - set(almost_done))

    def test_overlap_revisits_on_pass2_and_skipped_on_resume_or_explicit(self):
        from activemenus_lifecycle import plan_detail_pass
        catalog = self._synthetic_catalog()
        eligible = set(catalog["items"])
        large = catalog["contextual_categories"]["1"]["items"]
        accepted = {k: {"key": k} for k in large[:15]}

        # Pass 2 with overlap_rate > 0 draws revisits strictly from already-accepted items
        p2 = plan_detail_pass(
            catalog, eligible, accepted,
            target_fraction=0.4, max_per_section=20, overlap_rate=0.5,
            seed="overlap-pass-2",
        )
        self.assertTrue(p2["pending_keys"])
        self.assertTrue(p2["revisit_keys"])
        self.assertTrue(set(p2["revisit_keys"]) <= set(accepted))
        self.assertFalse(set(p2["revisit_keys"]) & set(p2["pending_keys"]))
        self.assertEqual(set(p2["visit_order"]), set(p2["pending_keys"]) | set(p2["revisit_keys"]))
        # Selection batch keys exclude overlap revisits so completion accounting stays pure
        self.assertFalse(set(p2["selection"]["selected_keys"]) & set(p2["revisit_keys"]))

        # Resuming an interrupted batch must NOT draw overlap revisits
        interrupted_prev = {"selected_keys": p2["selection"]["selected_keys"], "deferred_keys": []}
        partial_accepted = {**accepted, p2["pending_keys"][0]: {"key": p2["pending_keys"][0]}}
        resumed = plan_detail_pass(
            catalog, eligible, partial_accepted, interrupted_prev,
            target_fraction=0.4, max_per_section=20, overlap_rate=0.5,
            seed="resume-pass",
        )
        self.assertTrue(resumed["selection"]["resumed"])
        self.assertEqual(resumed["revisit_keys"], [])

        # Explicit --item-key selection must NOT draw overlap revisits
        explicit_plan = plan_detail_pass(
            catalog, eligible, accepted,
            explicit=[large[20]], overlap_rate=0.5, seed="explicit-pass",
        )
        self.assertEqual(explicit_plan["pending_keys"], [large[20]])
        self.assertEqual(explicit_plan["revisit_keys"], [])


class StorageDeduplicationAndParserTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, time as dt_time, timedelta, timezone
        from tempfile import TemporaryDirectory
        from zoneinfo import ZoneInfo
        from activemenus_browser import prove_context
        from activemenus_contract import SCHEMA
        from activemenus_lifecycle import batch_progress
        from scrape_activemenus_menu import save_body

        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.output = Path(self.root.name) / "menu.json"
        now = datetime.now(timezone.utc)
        then = (now - timedelta(minutes=1)).isoformat()
        tz = ZoneInfo("America/Detroit")
        local = now.astimezone(tz)
        slot = datetime.combine(local.date() + timedelta(days=1), dt_time(11, 30), tzinfo=tz)
        self.slot = slot.isoformat()
        self.target = storefront("https://fivestar.express/glue/express/83622")
        self.native = {
            "url": self.target.url, "observed_at": then, "merchant": "Camino Real Mexican Grill",
            "address": fixture("native")["address"], "scheduler": False,
            "fulfillment": f"Pickup > 11:30 AM, {slot.month}/{slot.day}",
        }

        def timed(name):
            return {**fixture(name), "started_at": then, "finished_at": then}

        rest_pkt = timed("restaurant")
        rest_pkt["url"] = rest_pkt["url"].replace("/D/", "/L/").replace("11/17/2026", slot.strftime("%m/%d/%Y")).replace("time=ASAP", "time=11:30")
        self.venue = parse_restaurant(source_body(rest_pkt), self.target)
        ctx_pkt = timed("contextual")
        ctx_pkt["url"] = ctx_pkt["url"].replace("shift=D", "shift=L").replace("TUESDAY", slot.strftime("%A").upper()) + "&time=11:30"
        ord_pkt = timed("ordinary")
        self.context = prove_context(self.native, self.target, rest_pkt["url"], ctx_pkt["url"],
                                     self.venue, "America/Detroit", self.slot)
        self.catalog = parse_catalog(source_body(ctx_pkt), source_body(ord_pkt), self.venue)
        self.bookend = {
            "restaurant": save_body(self.output, rest_pkt),
            "contextual": save_body(self.output, ctx_pkt),
            "ordinary": save_body(self.output, ord_pkt),
            "before": self.native,
            "after": self.native,
        }
        self.taco_key = "83622/1972120/307448997"
        self.botana_key = "83622/1972120/307448971"
        self.coffee_key = "83622/1972120/307448992"
        self.details = {}
        for key, fname in ((self.taco_key, "taco"), (self.botana_key, "botana"), (self.coffee_key, "coffee")):
            pkt = timed(fname)
            item = self.catalog["items"][key]
            self.details[key] = {
                "key": key, "context": self.context, "item": item,
                "source": save_body(self.output, pkt), "bookend": self.bookend,
                "value": parse_detail(source_body(pkt), item, self.venue),
                "before": self.native, "after": self.native,
                "egress": {"verified": True},
            }
        eligible = {k for k, v in self.catalog["items"].items() if v["eligible"]}
        batch = batch_progress({"selected_keys": list(self.details), "deferred_keys": []}, eligible, self.details)
        self.publication = {
            "schema": SCHEMA, "provider": "activemenus", "run_id": "run1",
            "source_url": self.target.url, "requested_pickup_at": self.slot,
            "context": self.context, "restaurant": self.venue, "catalog": self.catalog,
            "initial": self.bookend, "final": self.bookend, "details": self.details,
            "batch": batch, "failures": {}, "new_successful_keys": list(self.details),
            "batch_complete": True, "menu_complete": False, "restaurant_complete": False,
            "runtime_verified": True, "egress": {"verified": True},
        }

    def test_lossless_raw_compact_expand_checkpoint_and_publication(self):
        from activemenus_lifecycle import load_activemenus_checkpoint, validate_publication
        from menu_capture_storage import atomic_json
        from parse_activemenus_menu import compact_activemenus_document, expand_activemenus_document

        # Raw publication roundtrip + idempotency + validate_publication compatibility
        compacted = compact_activemenus_document(self.publication)
        self.assertEqual(compacted["option_groups_storage_version"], 1)
        self.assertEqual(len(compacted["option_groups_table"]), 5)
        self.assertTrue(all(k.startswith("og_") for k in compacted["option_groups_table"]))
        self.assertTrue(all(isinstance(ref, str) and ref.startswith("og_")
                            for ref in compacted["details"][self.taco_key]["value"]["option_groups"]))
        self.assertEqual(expand_activemenus_document(compacted), self.publication)
        self.assertEqual(compact_activemenus_document(compacted), compacted)
        # Both compacted AND legacy inline publications validate identically
        self.assertEqual(
            validate_publication(compacted, self.target, requested=self.slot),
            validate_publication(self.publication, self.target, requested=self.slot),
        )

        # Raw checkpoint compact -> disk -> load_activemenus_checkpoint transparent expansion
        checkpoint_doc = {
            "schema_version": 1,
            "source_url": self.target.url,
            "active_scope": "s1",
            "scopes": {
                "s1": {"context": self.context, "last_bookend": self.bookend, "entries": self.details, "batches": {}},
                "s2": {"context": self.context, "last_bookend": self.bookend, "entries": copy.deepcopy(self.details), "batches": {}},
            },
        }
        chk_path = Path(self.root.name) / "test.checkpoint.json"
        comp_chk = compact_activemenus_document(checkpoint_doc)
        # Same 5 option groups shared across both scopes collapse to 5 table entries instead of 10 inline copies
        self.assertEqual(len(comp_chk["option_groups_table"]), 5)
        atomic_json(chk_path, comp_chk)
        self.assertEqual(load_activemenus_checkpoint(chk_path, schema_version=1), checkpoint_doc)

        # Legacy inline checkpoint without option_groups_table loads unchanged
        legacy_chk = Path(self.root.name) / "legacy.checkpoint.json"
        atomic_json(legacy_chk, checkpoint_doc)
        self.assertEqual(load_activemenus_checkpoint(legacy_chk, schema_version=1), checkpoint_doc)

        # Corrupted / missing ref or unsupported version is strictly rejected
        broken = copy.deepcopy(compacted)
        broken["details"][self.taco_key]["value"]["option_groups"][0] = "og_deadbeef00"
        with self.assertRaisesRegex(SourceError, "missing_option_group_reference"):
            validate_publication(broken, self.target, requested=self.slot)
        bad_ver = {**compacted, "option_groups_storage_version": 99}
        with self.assertRaisesRegex(SourceError, "unsupported_option_groups_storage_version"):
            expand_activemenus_document(bad_ver)

    def test_parse_publication_dedup_cli_and_menu_matcher_load_menu(self):
        import subprocess
        import sys
        from menu_capture_storage import atomic_json
        from menu_matcher.adapters import load_menu
        from menu_matcher.engine import comparable, option_text
        from parse_activemenus_menu import compact_activemenus_document, parse_publication

        # Write compacted raw publication to disk and run parse_activemenus_menu.py CLI
        raw_path = Path(self.root.name) / "raw-pub.json"
        parsed_dedup_path = Path(self.root.name) / "parsed-dedup.json"
        parsed_inline_path = Path(self.root.name) / "parsed-inline.json"
        atomic_json(raw_path, compact_activemenus_document(self.publication))

        script = Path(__file__).with_name("parse_activemenus_menu.py")
        proc = subprocess.run([sys.executable, str(script), str(raw_path), str(parsed_dedup_path)],
                              check=True, capture_output=True, text=True)
        self.assertIn("77 items", proc.stdout)
        self.assertIn("5 deduplicated option groups", proc.stdout)
        subprocess.run([sys.executable, str(script), str(raw_path), str(parsed_inline_path), "--inline-options"],
                       check=True, capture_output=True, text=True)

        dedup_doc = json.loads(parsed_dedup_path.read_text())
        inline_doc = json.loads(parsed_inline_path.read_text())
        self.assertEqual(dedup_doc["option_groups_storage_version"], 1)
        self.assertEqual(len(dedup_doc["option_groups_table"]), 5)
        self.assertNotIn("option_groups_table", inline_doc)

        # Load both through menu_matcher.adapters.load_menu and verify full parity
        loaded_dedup = load_menu(parsed_dedup_path, "camino-real", "activemenus")
        loaded_inline = load_menu(parsed_inline_path, "camino-real", "activemenus")
        self.assertEqual(len(loaded_dedup), len(loaded_inline))
        regular = [item for item in loaded_dedup if item.category.casefold() != "most ordered"]
        popular = [item for item in loaded_dedup if item.category.casefold() == "most ordered"]
        self.assertEqual(len(regular), 77)
        self.assertEqual(len(popular), len(self.catalog["popularity"]))
        self.assertTrue(all(item.fulfillment == "pickup" for item in loaded_dedup))
        self.assertTrue(all(item.category and item.category != "Uncategorized" for item in regular))
        self.assertTrue(all(item.provenance["id_scope"] == "source" for item in regular))

        taco = next(item for item in regular if item.id == "307448997")
        self.assertEqual(taco.price_cents, 1563)
        self.assertTrue(comparable(taco, taco))
        self.assertEqual(len(taco.options), 3)
        self.assertIn("Flour Tortillas", option_text(taco.options))
        self.assertIn("Fine Steak", option_text(taco.options))
        for a, b in zip(loaded_dedup, loaded_inline):
            self.assertEqual((a.id, a.name, a.category, a.price_cents, a.fulfillment, a.options),
                             (b.id, b.name, b.category, b.price_cents, b.fulfillment, b.options))

        # Cloned per-item POS option IDs across repeated items collapse to 3 unique groups in parsed output
        cloned_pub = copy.deepcopy(self.publication)
        cloned_pub["details"] = {}
        taco_groups = self.details[self.taco_key]["value"]["option_groups"]
        for idx, (k, item) in enumerate(list(self.catalog["items"].items())[:20]):
            g_copy = copy.deepcopy(taco_groups)
            for g_i, g in enumerate(g_copy):
                g["id"] = str(500000 + idx * 10 + g_i)
                for c_i, c in enumerate(g["choices"]):
                    c["id"] = str(9000000 + idx * 100 + g_i * 10 + c_i)
            cloned_pub["details"][k] = {
                **self.details[self.taco_key],
                "key": k, "item": item,
                "value": {"id": item["id"], "price_cents": item["price_cents"], "option_groups": g_copy, "unresolved_rules": []},
            }
        parsed_cloned_dedup = parse_publication(cloned_pub, dedup_options=True)
        parsed_cloned_inline = parse_publication(cloned_pub, dedup_options=False)
        self.assertEqual(parsed_cloned_dedup["counts"]["option_group_refs"], 60)
        self.assertEqual(parsed_cloned_dedup["counts"]["option_groups_unique"], 3)
        self.assertLess(
            len(json.dumps(parsed_cloned_dedup, indent=2)),
            len(json.dumps(parsed_cloned_inline, indent=2)) * 0.65,
        )


class FleetReadinessAndWorkerTests(unittest.TestCase):
    def _make_manifest(self, root):
        manifest = root / "targets.json"
        manifest.write_text(json.dumps({
            "provider": "activemenus",
            "targets": [{
                "name": "Camino Real Mexican Grill",
                "city": "Wyandotte",
                "street": "3851 Fort Street",
                "ordering_url": "https://www.fivestar.express/glue/express/83622?pickup=true",
            }],
        }))
        return manifest

    def test_continuous_run_allowed_without_once_and_sampling_flags_forwarded(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import orchestrate_menu_harvests as fleet
        import orchestrate_activemenus_harvests as orch

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = self._make_manifest(root)
            # Continuous --run (without --once) must NOT raise development_requires_once
            args = fleet.parser().parse_args([
                "--providers", "activemenus",
                "--activemenus-targets", str(manifest),
                "--activemenus-output-dir", str(root / "out"),
                "--log-dir", str(root / "logs"),
                "--target-fraction", "0.38",
                "--max-per-section", "20",
                "--overlap-rate", "0.12",
                "--average-concurrency", "2",
                "--run",
            ])
            args.output_dir = args.activemenus_output_dir
            provider = orch.provider_adapter(args)
            targets = provider.load_targets()
            self.assertEqual(len(targets), 1)
            self.assertEqual(args.activemenus_max_option_items, 0)
            self.assertEqual(args.activemenus_max_source_requests, 0)

            # Verify launch_worker forwards sampling_cli_flags (target_fraction, max_per_section, overlap_rate)
            state = {
                "jobs": {},
                "_launch_sampling": {"target_fraction": 0.41, "max_per_section": 20, "overlap_rate": 0.12},
            }
            launched = []
            with patch.object(orch.subprocess, "Popen") as popen:
                popen.return_value.pid = 4242
                job = orch.launch_worker("profile-a", targets[0], "pickup", 3.8, state, args)
                launched.append(popen.call_args.args[0])
            cmd = launched[0]
            self.assertEqual(cmd[cmd.index("--target-fraction") + 1], "0.41")
            self.assertEqual(cmd[cmd.index("--max-per-section") + 1], "20")
            self.assertEqual(cmd[cmd.index("--overlap-rate") + 1], "0.12")
            self.assertNotIn("--mean-per-section", cmd)
            self.assertNotIn("--require-headed", cmd)
            self.assertEqual(state["jobs"][job["job_id"]]["pid"], 4242)

            # Verify legacy --mean-per-section + --activemenus-require-headed + explicit limits still work
            legacy_args = fleet.parser().parse_args([
                "--providers", "activemenus",
                "--activemenus-targets", str(manifest),
                "--activemenus-output-dir", str(root / "out"),
                "--activemenus-max-option-items", "2",
                "--activemenus-max-source-requests", "12",
                "--activemenus-require-headed",
                "--log-dir", str(root / "logs"),
                "--mean-per-section", "1.5",
                "--average-concurrency", "1",
            ])
            legacy_args.output_dir = legacy_args.activemenus_output_dir
            legacy_state = {"jobs": {}}
            with patch.object(orch.subprocess, "Popen") as popen:
                popen.return_value.pid = 4243
                orch.launch_worker("profile-b", targets[0], "pickup", 1.5, legacy_state, legacy_args)
                legacy_cmd = popen.call_args.args[0]
            self.assertEqual(legacy_cmd[legacy_cmd.index("--mean-per-section") + 1], "1.5")
            self.assertNotIn("--target-fraction", legacy_cmd)
            self.assertIn("--require-headed", legacy_cmd)
            self.assertEqual(legacy_cmd[legacy_cmd.index("--detail-limit") + 1], "2")
            self.assertEqual(legacy_cmd[legacy_cmd.index("--request-limit") + 1], "12")

    def test_worker_forwards_sampling_and_require_headed_to_capture(self):
        from dataclasses import asdict
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import orchestrate_activemenus_harvests as orch

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool.json"
            profile_map = root / "profiles.json"
            secrets = root / "secrets.env"
            pool.write_text(json.dumps({"providers": {"dc": {
                "kind": "static",
                "auth": {"username_env": "U", "password_env": "P"},
                "endpoints": [{"id": "r1", "host": "proxy.test", "port": 8000}],
            }}}))
            profile_map.write_text(json.dumps({"profiles": [{"profile_id": "p1", "route_id": "r1"}]}))
            secrets.write_text("U=user\nP=pass\n")
            target = orch.Target("Camino Real Mexican Grill", "Wyandotte", "3851 Fort Street",
                                 "https://www.fivestar.express/glue/express/83622?pickup=true")
            done = root / "job.done.json"
            output = root / "out.json"
            captured_args = []

            def fake_capture(parsed_cli):
                captured_args.append(parsed_cli)
                return 0

            argv = [
                "--profile", "p1", "--target-json", json.dumps(asdict(target)),
                "--output", str(output), "--done-file", str(done), "--run-id", "run42",
                "--pool", str(pool), "--profile-map", str(profile_map), "--secrets", str(secrets),
                "--request-limit", "0", "--age", "24", "--detail-limit", "0",
                "--target-fraction", "0.38", "--max-per-section", "20", "--overlap-rate", "0.12",
                "--require-headed",
            ]
            with patch.object(orch, "capture", side_effect=fake_capture), \
                 patch.object(orch.sys, "argv", ["orchestrate_activemenus_harvests.py", *argv]):
                orch.main()
            self.assertEqual(len(captured_args), 1)
            parsed = captured_args[0]
            self.assertEqual(parsed.target_fraction, 0.38)
            self.assertEqual(parsed.max_per_section, 20)
            self.assertEqual(parsed.overlap_rate, 0.12)
            self.assertIsNone(parsed.mean)
            self.assertTrue(parsed.require_headed)
            self.assertEqual(parsed.detail_limit, 0)
            self.assertEqual(parsed.max_source_requests, 0)

    def test_capture_uses_session_location_accepts_headless_and_runs_multipass_with_overlap_and_dedup(self):
        from datetime import datetime, time as dt_time, timedelta, timezone
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        import os
        import orchestrate_activemenus_harvests as orch
        import scrape_activemenus_menu as scraper
        from parse_activemenus_menu import expand_activemenus_document

        tz = ZoneInfo("America/Detroit")
        now_dt = datetime.now(timezone.utc)
        local = now_dt.astimezone(tz)
        slot = datetime.combine(local.date() + timedelta(days=1), dt_time(11, 30), tzinfo=tz)
        slot_iso = slot.isoformat()
        target = storefront("https://www.fivestar.express/glue/express/83622")

        # Build a 3-item menu from real Camino Real fixtures (taco, botana, coffee)
        rest_pkt = copy.deepcopy(fixture("restaurant"))
        rest_pkt["url"] = (rest_pkt["url"].replace("/D/", "/L/")
                           .replace("11/17/2026", slot.strftime("%m/%d/%Y"))
                           .replace("time=ASAP", "time=11:30"))
        ctx_pkt = copy.deepcopy(fixture("contextual"))
        ctx_pkt["url"] = (ctx_pkt["url"].replace("shift=D", "shift=L")
                          .replace("TUESDAY", slot.strftime("%A").upper()) + "&time=11:30")
        ord_pkt = copy.deepcopy(fixture("ordinary"))
        keep_ids = {"307448997", "307448971", "307448992"}
        for pkt, count_field in ((ctx_pkt, "item_count"), (ord_pkt, "items_count")):
            new_sections = []
            total = 0
            for sec in pkt["body"]["sections"]:
                if sec["menuHeadingId"] == "POPULAR":
                    matches = [m for m in sec["menuItems"] if str(m["menuItemId"]) in keep_ids]
                    if matches:
                        new_sections.append({**sec, "menuItems": matches})
                        total += len(matches)
                    continue
                matches = [m for m in sec["menuItems"] if str(m["menuItemId"]) in keep_ids]
                if matches:
                    new_sections.append({**sec, "menuItems": matches})
                    total += len(matches)
            pkt["body"]["sections"] = new_sections
            pkt["body"][count_field] = total

        detail_by_id = {
            "307448997": fixture("taco"),
            "307448971": fixture("botana"),
            "307448992": fixture("coffee"),
        }
        seen_clients = []
        fetch_log = []
        headless_flag = [True]
        corrupt_revisit_id = [None]
        base_clock = [datetime.now(timezone.utc) - timedelta(seconds=30)]

        class FakeClient:
            def __init__(self, server, user_id, proxy=None, *, geo_mode=None):
                self.server = server
                self.user_id = user_id
                self.geo_mode = geo_mode
                self.proxy = {"host": "proxy.test", "port": 8000, "username": "u", "password": "p"}
                self.route_verified = False
                self.egress_evidence = None
                self.health_info = {"backend": "official-camoufox", "headless": headless_flag[0]}
                self._open = False
                self._tick = 0
                seen_clients.append(self)

            def current_tab(self):
                return "tab-1" if self._open else None

            def open_tab(self, url, lat, lon, timezone_id):
                self._open = True
                self.route_verified = True
                self.egress_evidence = {
                    "verified": True,
                    "method": "browser_ip_echo_vs_direct",
                    "location": {"point": [lat, lon], "locale": "en-US", "timezone": timezone_id},
                }
                return "tab-1"

            def close_session(self, *, strict=False):
                self._open = False

            def evaluate(self, tab, expr, timeout=90):
                self._tick += 1
                ts = (base_clock[0] + timedelta(milliseconds=self._tick * 10)).isoformat()
                if "performance.getEntriesByType" in expr:
                    return {
                        "url": target.url,
                        "observed_at": ts,
                        "merchant": "Camino Real Mexican Grill",
                        "address": fixture("native")["address"],
                        "fulfillment": f"Pickup > 11:30 AM, {slot.month}/{slot.day}",
                        "scheduler": False,
                        "time_open": False,
                        "modes": ["Pickup"],
                        "time_label": "Select your pickup time",
                        "current_time": "11:30 AM",
                        "active_day": f"{slot.month}/{slot.day}",
                        "day_chips": [f"{slot.month}/{slot.day}"],
                        "choices": ["11:30 AM"],
                        "cookie": None,
                        "native_cards": 3,
                        "resources": [
                            {"url": rest_pkt["url"], "start": 10, "finish": 20},
                            {"url": ctx_pkt["url"], "start": 25, "finish": 35},
                        ],
                    }
                # FETCH call: parse JSON payload at end of `(<FETCH>)(<payload>)`
                payload_json = expr.rsplit(")(", 1)[1][:-1]
                req_url = json.loads(payload_json)["url"]
                fetch_log.append(req_url)
                if req_url == rest_pkt["url"]:
                    body = copy.deepcopy(rest_pkt["body"])
                elif req_url == ctx_pkt["url"]:
                    body = copy.deepcopy(ctx_pkt["body"])
                elif "/skip-options" in req_url:
                    body = copy.deepcopy(ord_pkt["body"])
                else:
                    item_id = req_url.split("/menu-item/")[1].split("/")[0]
                    body = copy.deepcopy(detail_by_id[item_id]["body"])
                    if corrupt_revisit_id[0] == item_id:
                        body["menuOptions"][0]["maxSelect"] = "0"
                return {
                    "url": req_url,
                    "status": 200,
                    "content_type": "application/json; charset=utf-8",
                    "body": body,
                    "malformed": False,
                    "started_at": ts,
                    "finished_at": ts,
                }

        with TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CAMOUFOX_PROXY_KIND": "static"}), \
             patch.object(scraper.Browser, "prepare", lambda self, req, tz_name: None):
            output = Path(tmp) / "camino.json"
            saved_target = orch.Target("Camino Real Mexican Grill", "Wyandotte", "3851 Fort Street", target.url)

            # 1) --require-headed rejects headless backend as profile failure (NOT target_failure)
            cli_headed = scraper.parser().parse_args([
                target.url, "--output", str(output), "--user", "p1", "--run-id", "run_headed",
                "--pickup-at", slot_iso, "--request-delay", "0", "--retry-delay", "0",
                "--require-headed",
            ])
            code = scraper.capture(cli_headed, client_class=FakeClient)
            self.assertEqual(code, 1)
            self.assertEqual(seen_clients[-1].geo_mode, "session-location")
            m_headed = orch.metrics(output, saved_target, requested=slot_iso)
            self.assertEqual(m_headed["failure_kind"], "official_headed_backend_required")
            self.assertTrue(m_headed["unproductive"])
            self.assertEqual(m_headed.get("failure_effect"), "profile")
            self.assertIsNone(m_headed["target_failure"])

            # 2) Pass 1 (headless default!): fetch 1 item via --item-key so 2 remain
            base_clock[0] = datetime.now(timezone.utc) - timedelta(seconds=20)
            cli_p1 = scraper.parser().parse_args([
                target.url, "--output", str(output), "--user", "p1", "--run-id", "run_p1",
                "--pickup-at", slot_iso, "--request-delay", "0", "--retry-delay", "0",
                "--item-key", "83622/1972120/307448997",
            ])
            self.assertEqual(scraper.capture(cli_p1, client_class=FakeClient), 0)
            self.assertEqual(seen_clients[-1].geo_mode, "session-location")
            raw_p1 = json.loads(output.read_text())
            self.assertEqual(raw_p1["option_groups_storage_version"], 1)
            self.assertEqual(len(raw_p1["option_groups_table"]), 3)
            self.assertFalse(raw_p1["menu_complete"])
            m_p1 = orch.metrics(output, saved_target, requested=slot_iso)
            self.assertTrue(m_p1["accepted"])
            self.assertEqual(m_p1["successful"], 1)
            self.assertFalse(m_p1["menu_complete"])

            # 3) Pass 2 (proportional --target-fraction 0.38 + --overlap-rate 1.0):
            #    <=5 remaining items absorbed via finish_tail=5 AND already-captured taco revisited cleanly!
            fetch_log.clear()
            base_clock[0] = datetime.now(timezone.utc) - timedelta(seconds=10)
            cli_p2 = scraper.parser().parse_args([
                target.url, "--output", str(output), "--user", "p1", "--run-id", "run_p2_overlap",
                "--pickup-at", slot_iso, "--request-delay", "0", "--retry-delay", "0",
                "--target-fraction", "0.38", "--max-per-section", "20", "--overlap-rate", "1.0",
            ])
            self.assertEqual(scraper.capture(cli_p2, client_class=FakeClient), 0)
            raw_p2 = json.loads(output.read_text())
            self.assertTrue(raw_p2["menu_complete"])
            self.assertEqual(raw_p2["option_groups_storage_version"], 1)
            self.assertEqual(len(raw_p2["option_groups_table"]), 5)
            # Revisit did not pollute new_successful_keys or break batch/menu completion
            self.assertEqual(set(raw_p2["new_successful_keys"]), {"83622/1972120/307448971", "83622/1972120/307448992"})
            self.assertEqual(set(raw_p2["details"]), {"83622/1972120/307448997", "83622/1972120/307448971", "83622/1972120/307448992"})
            self.assertEqual(raw_p2.get("revisited_keys"), ["83622/1972120/307448997"])
            self.assertTrue(any("/menu-item/307448997/" in u for u in fetch_log))
            # Checkpoint on disk is also compacted and transparently readable by metrics()
            chk_disk = json.loads(Path(f"{output}.checkpoint.json").read_text())
            self.assertEqual(chk_disk["option_groups_storage_version"], 1)
            self.assertEqual(len(chk_disk["option_groups_table"]), 5)
            self.assertEqual(len(expand_activemenus_document(raw_p2)["details"]), 3)
            m_p2 = orch.metrics(output, saved_target, requested=slot_iso)
            self.assertTrue(m_p2["accepted"])
            self.assertTrue(m_p2["menu_complete"])
            self.assertEqual(m_p2["successful"], 3)
            self.assertEqual(m_p2["new_successful"], 2)

            # 4) Verify revisit unresolved_rules failure preserves existing valid receipt without corrupting checkpoint
            output2 = Path(tmp) / "camino-revisit-fail.json"
            base_clock[0] = datetime.now(timezone.utc) - timedelta(seconds=15)
            cli_r1 = scraper.parser().parse_args([
                target.url, "--output", str(output2), "--user", "p1", "--run-id", "run_r1",
                "--pickup-at", slot_iso, "--request-delay", "0", "--retry-delay", "0",
                "--item-key", "83622/1972120/307448997",
            ])
            self.assertEqual(scraper.capture(cli_r1, client_class=FakeClient), 0)
            corrupt_revisit_id[0] = "307448997"
            base_clock[0] = datetime.now(timezone.utc) - timedelta(seconds=5)
            cli_r2 = scraper.parser().parse_args([
                target.url, "--output", str(output2), "--user", "p1", "--run-id", "run_p2_overlap",
                "--pickup-at", slot_iso, "--request-delay", "0", "--retry-delay", "0",
                "--target-fraction", "0.38", "--max-per-section", "20", "--overlap-rate", "1.0",
            ])
            self.assertEqual(scraper.capture(cli_r2, client_class=FakeClient), 0)
            raw_r2 = json.loads(output2.read_text())
            self.assertTrue(raw_r2["menu_complete"])
            self.assertIn("83622/1972120/307448997", raw_r2["details"])
            self.assertNotIn("83622/1972120/307448997", raw_r2["failures"])
            m_r2 = orch.metrics(output2, saved_target, requested=slot_iso)
            self.assertTrue(m_r2["accepted"])
            self.assertTrue(m_r2["menu_complete"])
