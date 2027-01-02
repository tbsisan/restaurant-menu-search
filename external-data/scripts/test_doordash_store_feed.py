"""Exercise both storepageFeed projections through the real discovery adapter."""
import argparse
import json
import subprocess

import pytest

import parse_doordash_itempage as parser
import spike_doordash_network_capture as dd

URL = "https://www.doordash.com/store/pizza-42/78/?pickup=true"
MODE = "FULFILLMENT_METHOD_PICKUP"


def apollo():
    card = dict(__typename="MenuPageItem", id="12", name="Pie", description="Tomato",
                displayPrice="$$8.50+", ratingDisplayString="96% (1,230)")
    groups = [dict(name="Most Ordered", id="popular-items", items=[card]),
              dict(name="Pizza", id="category-13", items=[card])]
    manifest = [dict(name=g["name"], id=g["id"].removeprefix("category-"),
                     numItems=1, next=dict(cursor="")) for g in groups]
    feed = dict(storeHeader=dict(id="42"), menuBook=dict(id="78", menuCategories=manifest),
                itemLists=groups)
    query = dict(variables=dict(storeId="42", menuId=None, fulfillmentType="Pickup"),
                 data=dict(storepageFeed=feed))
    return dict(additionalPlatformProps=dict(apolloCacheData=[query]))


def card(key, number=12, name="Pie"):
    tracking = "rx-item-card-" + ("horizontal" if key == "grid" else "vertical")
    return dict(key=key, data={
        "props.item-id": f"i_{number}", "props.store-id": "42", "props.menu-id": "78",
        "props.fulfillment-method": MODE, "props.component-tracking-id": tracking,
        "title.content": name, "props.currency-code": "USD",
        tracking + ".on-tap": {"action": {"parameters": {
            "path": f"mosaic-item?store_id=42&menu_id=78&item_id=i_{number}"}}},
    })


def mosaic():
    regular = card("grid")
    regular["data"].update({
        "description.content": "Tomato", "price-slot.children": [
            {"data": {"dollar.content": "8", "cent.content": "50+"}}],
        "callout-secondary-slot.children": [{"data": {"props.text": "96% (1,230)"}}],
    })
    blocks = [
        {"props.section-title": "Picked for you", "props.category-id": "picked",
         "items.children": [card("first", 34, "Special"), card("second")]},
        {"props.section-title": "Most ordered", "props.category-id": "popular",
         "items.children": [card("popular")]},
        {"props.section-title": "$$12 Deals", "props.category-id": "id-13"},
        {"rx-item-category-grid.children": [regular]},
    ]
    components = [dict(content=dict(elements=[dict(data=data)])) for data in blocks]
    data = dict(page_metadata=dict(selected_menu_id="78", selected_fulfillment_method=MODE),
                mosaic_page_response=dict(page_name="rx_store", components=components))
    return dict(initialReactQueryState=dict(queries=[
        dict(queryKey=["unrelated"]), dict(queryKey=["storepageFeed"], state=dict(data=data))]))


def extract(props, **overrides):
    """Run the actual JavaScript in Node with a small model of each rendered DOM."""
    record = [[None, None, None, dict(platformProps=props)]]
    payload = "self.__next_f.push(" + json.dumps([1, "75:" + json.dumps(record) + "\n"]) + ")"
    harness = r"""
    const vm = require('vm'), p = JSON.parse(require('fs').readFileSync(0, 'utf8'));
    const location = {href:p.url};
    const titles = ['Picked for you', 'Most ordered', '$12 Deals'];
    const gridCard = {querySelector: s => s.includes('title')
      ? {dataset:{ccComponent:p.key}, textContent:p.name}
      : {textContent:s.includes('dollar') ? '8' : p.cents}};
    const document = {
      body: {innerText:p.text},
      scripts: p.scripts.map(textContent => ({textContent})),
      querySelectorAll: s => {
        if (s === 'h2') return ['Most Ordered','Pizza'].map(textContent => ({textContent}));
        if (s.includes('category-nav')) return titles.map(innerText => ({innerText}));
        if (s.includes('carousel')) return ['2','1'].map(ccItemCount =>
          ({querySelector: () => ({dataset:{ccItemCount}})}));
        if (s.includes('category-grid')) return [{dataset:{ccItemCount:p.count},
          querySelectorAll: () => [gridCard]}];
        if (s.includes('rx-item-card')) return [gridCard];
        throw Error('Unexpected selector');
      }
    };
    console.log(JSON.stringify(vm.runInNewContext(p.js, {document,location,URLSearchParams})));
    """
    fixture = dict(url=URL, js=dd.STORE_FEED_JS, scripts=[payload], key="grid", name="Pie", cents="50+")
    return json.loads(subprocess.check_output(
        ["node", "-e", harness], input=json.dumps({**fixture, **overrides}), text=True, timeout=10))


class Browser:
    def __init__(self, feed, *, mosaic_count=0, final=None):
        self.feed = feed
        self.state = dict(url=URL, feed_candidate=True, rendered_menu_card_count=1,
                          mosaic_card_count=mosaic_count, problem_signals=[])
        self.final = final or {}
        self.states = 0
        self.card = dict(item_id="12", name="Pie", card_price="$8.50+", section="Pizza")
        self.scrolls = []

    def evaluate(self, tab, expression):
        if expression == dd.DISCOVERY_PAGE_STATE_JS:
            self.states += 1
            return {**self.state, **(self.final if self.states > 1 else {})}
        if expression == dd.STORE_FEED_JS:
            return self.feed
        return {
            dd.PAGE_IDENTITY_JS: {"url": URL, "title": "Pizza"},
            dd.DISMISS_PROBE_JS: {"visible": False},
            dd.RESET_COLLECTION_JS: {"url": URL},
            dd.COLLECT_STEP_JS: {"items": [self.card]},
            dd.SCROLL_TOP_PROBE_JS: {"found": True, "visible": True},
            dd.SCROLL_STATE_JS: {"y": 0, "h": 800, "viewport": 800},
        }[expression]

    def scroll(self, tab, amount, direction="down"):
        self.scrolls.append(amount)


class TallHeader(Browser):
    """Category headings are present, but cards mount below the first viewport."""
    def __init__(self, feed, **kwargs):
        super().__init__(feed, **kwargs)
        self.state.update(rendered_menu_card_count=0, category_headings=['Most Ordered', 'Pizza'])
        self.feed_reads = self.resets = 0

    def evaluate(self, tab, expression):
        if expression == dd.RESET_COLLECTION_JS:
            self.resets += 1
        if expression == dd.STORE_FEED_JS:
            self.feed_reads += 1
            assert self.resets == self.feed_reads
        if expression == dd.COLLECT_STEP_JS and not self.scrolls:
            return {'items': []}
        if expression == dd.SCROLL_STATE_JS:
            return {'y': 400 if self.scrolls else 0, 'h': 1200, 'viewport': 800}
        return super().evaluate(tab, expression)


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(dd.time, "sleep", lambda _: None)


def test_complete_feed_before_first_card_skips_render_wait_and_scrolling():
    browser = TallHeader(extract(apollo()))
    items, result = dd.collect_items(browser, 'tab')
    assert result['initial_wait']['outcome'] == 'feed_verified_before_cards'
    assert result['initial_wait']['polls'] == 1
    assert result['stop_reason'] == 'structured_verified'
    assert result['structured']['rendered_cards'] == 0
    assert browser.feed_reads == 1 and not browser.scrolls
    assert [(i['item_id'], i['card_price']) for i in items] == [('12', '$8.50+')]


def test_incomplete_early_feed_waits_for_cards_and_tries_again():
    class Hydrating(TallHeader):
        def evaluate(self, tab, expression):
            data = super().evaluate(tab, expression)
            if expression == dd.STORE_FEED_JS and self.feed_reads == 1:
                return {'url': URL, 'error': 'item_count_mismatch'}
            if expression == dd.COLLECT_STEP_JS:
                return {'items': [self.card]}
            return data
    browser = Hydrating(extract(apollo()), final={'rendered_menu_card_count': 1})
    items, result = dd.collect_items(browser, 'tab')
    assert len(items) == 1 and result['initial_wait']['outcome'] == 'menu_cards_rendered'
    assert browser.feed_reads == 2 and result['structured']['rendered_cards'] == 1
    assert not browser.scrolls


def test_failed_early_feed_falls_back_to_short_first_scroll():
    browser = TallHeader({'url': URL, 'error': 'item_count_mismatch'})
    items, result = dd.collect_items(browser, 'tab')
    assert result['initial_wait']['outcome'] == 'timed_out_without_menu_cards'
    assert browser.feed_reads == 2 and browser.scrolls[0] == 400
    assert result['source'] == 'live_virtualized_scroll'
    assert [i['item_id'] for i in items] == ['12']


@pytest.mark.parametrize('final', [{'url': URL.replace('78', '99')}, {'problem_signals': ['access denied']}])
def test_verified_early_feed_still_requires_stable_page(final):
    browser = TallHeader(extract(apollo()), final=final)
    items, result = dd.collect_items(browser, 'tab')
    assert not items and result['status'] == 'incomplete' and not browser.scrolls


def test_early_feed_daypart_respects_requested_store():
    browser = TallHeader(extract(apollo()))
    browser.route_verified = True
    browser._post = lambda path, payload: None
    items, result = dd._navigate_and_read_doordash_feed(browser, 'tab', URL, '99')
    assert not items and result['error'] == 'store_id_mismatch' and not browser.feed_reads
    items, result = dd._navigate_and_read_doordash_feed(browser, 'tab', URL, '42')
    assert len(items) == 1 and browser.feed_reads == 1 and not browser.scrolls


@pytest.mark.parametrize("layout", ["apollo", "mosaic"])
def test_default_inventory_and_detail_projection(layout, tmp_path):
    new = layout == "mosaic"
    browser = Browser(extract(mosaic() if new else apollo()), mosaic_count=int(new))
    progress = []
    output = tmp_path / "items.json"
    items, discovery = dd.collect_items(browser, "tab", checkpoint_path=output,
        progress_callback=lambda items, state: progress.append((len(items), state["stop_reason"])))
    assert discovery["source"] == "live_structured" and discovery["status"] == "complete"
    assert discovery["structured"]["layout"] == layout
    assert discovery["structured"]["placements"] == (4 if new else 2)
    assert not browser.scrolls and discovery["scrolls_attempted"] == 0
    assert progress == [(len(items), "structured_verified")]
    assert json.loads(output.read_text()) == items
    assert [item["item_id"] for item in items] == (["12", "34"] if new else ["12"])
    pie = items[0]
    assert pie["sections"] == (["$12 Deals"] if new else ["Pizza"])
    assert pie["shelf_positions"] == ({"Picked for you": 2, "Most ordered": 1} if new else {"Most Ordered": 1})
    assert (pie["card_price"], pie["like_percent"], pie["like_review_count"]) == ("$8.50+", 96, 1230)
    parsed = parser.parse_item({**pie, "item_page": {"itemHeader": {"name": "Pie", "unitAmount": 850}}})
    assert parsed["ingredients_or_description"] == "Tomato"
    assert parsed["shelf_positions"] == pie["shelf_positions"]
    if new:
        assert items[1]["card_price"] is None and items[1]["sections"] == ["Uncategorized"]


@pytest.mark.parametrize("change,reason", [
    ({"count": "2"}, "item_count_mismatch"), ({"name": "Other"}, "rendered_card_mismatch"),
    ({"key": "wrong"}, "rendered_card_mismatch"), ({"cents": "50"}, "rendered_card_mismatch"),
])
def test_unverified_new_grid_cannot_be_certified_by_partial_legacy_cards(change, reason):
    feed = extract(mosaic(), **change)
    _, discovery = dd.collect_items(Browser(feed, mosaic_count=1), "tab")
    assert discovery["structured"]["error"] == reason
    assert discovery["status"] == "incomplete"


def test_malformed_mosaic_badge_identifies_where_without_dumping_page_data():
    props = mosaic()
    blocks = props["initialReactQueryState"]["queries"][1]["state"]["data"]["mosaic_page_response"]["components"]
    grid = blocks[-1]["content"]["elements"][0]["data"]["rx-item-category-grid.children"]
    grid[0]["data"]["tag-slot.children"] = {"unexpected": "private-value"}
    feed = extract(props)
    items, evidence = dd.read_store_feed(Browser(feed), "tab", URL, {"url": URL})
    assert not items and evidence["error"] == "invalid_feed"
    assert evidence["diagnostic"] == dict(stage="badges", component=3, position=0, type="type")
    assert "private-value" not in json.dumps(evidence)


@pytest.mark.parametrize("selection", ["78", "$undefined"])
def test_mismatched_item_action_rejected(selection):
    props = mosaic()
    data = props["initialReactQueryState"]["queries"][1]["state"]["data"]
    data["page_metadata"]["selected_menu_id"] = selection
    blocks = data["mosaic_page_response"]["components"]
    blocks[-1]["content"]["elements"][0]["data"]["rx-item-category-grid.children"][0]["data"]["props.item-id"] = "i_13"
    assert extract(props)["error"] == "card_identity_mismatch"


@pytest.mark.parametrize("problem", ["missing", "truncated", "pagination", "count", "rendered", "ambiguous"])
def test_legacy_scroll_fallback_uses_only_observed_cards(problem):
    props = apollo()
    queries = props["additionalPlatformProps"]["apolloCacheData"]
    category = queries[0]["data"]["storepageFeed"]["menuBook"]["menuCategories"][1]
    if problem == "pagination":
        category["next"]["cursor"] = "more"
    if problem == "count":
        category["numItems"] = 2
    if problem == "ambiguous":
        queries.append(queries[0])
    overrides = {"missing": [], "truncated": ["self.__next_f.push([1,"]}.get(problem)
    feed = extract(props, scripts=overrides) if overrides is not None else extract(props)
    browser = Browser(feed)
    if problem == "rendered":
        browser.card["item_id"] = "99"
    items, discovery = dd.collect_items(browser, "tab")
    assert discovery["structured"]["error"]
    assert discovery["source"] == "live_virtualized_scroll" and discovery["status"] == "complete"
    assert [i["item_id"] for i in items] == [browser.card["item_id"]]
    assert items[0]["like_percent"] is None and "shelf_positions" not in items[0]


@pytest.mark.parametrize("key,value", [("store_id", "43"), ("menu_id", "79"), ("mode", "Delivery")])
def test_identity_checked_against_current_url(key, value):
    feed = {**extract(apollo()), key: value}
    with pytest.raises(ValueError, match="feed_identity_mismatch"):
        dd.store_feed_items(feed, URL)


@pytest.mark.parametrize("final", [{"url": URL.replace("78", "99")}, {"problem_signals": ["access denied"]}])
def test_page_changed_during_read_never_publishes_candidate(final):
    observed = []
    items, discovery = dd.collect_items(Browser(extract(apollo()), final=final), "tab",
                                        checkpoint_callback=observed.append)
    assert discovery["status"] == "incomplete" and items == [] and observed == [[]]


def test_incremental_harvest_uses_numeric_ids_and_resumes_details(tmp_path, monkeypatch):
    browser = Browser(extract(mosaic()), mosaic_count=1)
    browser.proxy = dict(host="proxy.test", port=8000, username="test", password="test")
    browser.current_tab = lambda: "tab"
    query = tmp_path / "query"
    query.write_text("fixture")
    monkeypatch.setattr(dd, "QUERY_PATH", query)
    monkeypatch.setattr(dd, "verify_existing_capture_profile", lambda *a: None)
    monkeypatch.setattr(dd.Pacer, "maybe_browse_menu", lambda *a: None)
    monkeypatch.setattr(dd, "browse_to_menu_section", lambda *a: None)
    calls = []

    def fetch(client, tab, store, item_id, query, fulfillment_type):
        calls.append((store, item_id, fulfillment_type))
        return {"ok": True, "item_page": {"itemHeader": {"id": item_id}},
                "diagnostic": {"outcome": "success", "fulfillment_type": fulfillment_type}}

    monkeypatch.setattr(dd, "fetch_item_page", fetch)
    output = tmp_path / "harvest.json"
    args = argparse.Namespace(store_id="42", output=output, url=URL, order_mode="pickup",
        items_file=None, sample_per_section=0, incremental_per_section=0, incremental_mean_per_section=None,
        incremental_target_fraction=1.0, sample_seed=1, limit=0, resume=True, pacing="fast", latitude=0,
        longitude=0, timezone="America/Detroit")
    dd.cmd_harvest(browser, args)
    dd.cmd_harvest(browser, args)
    assert sorted(calls) == [("42", "12", "Pickup"), ("42", "34", "Pickup")]
    saved = dd.read_harvest_checkpoint(output)
    assert len(saved["items"]) == 2 and saved["complete"]
    assert saved["harvest"]["discovery"]["source"] == "live_structured"
    assert saved["items"][0]["shelf_positions"]["Most ordered"] == 1
    assert len(dd.read_discovery_history(dd.discovery_history_path(output))["snapshots"]) == 2


def test_delivery_feed_uses_the_same_inventory_checks():
    props = json.loads(json.dumps(mosaic()).replace(MODE, "FULFILLMENT_METHOD_DELIVERY"))
    url = URL.split("?")[0]
    feed = extract(props, url=url, count="1")
    assert feed["mode"] == "Delivery"
    assert [i["item_id"] for i in dd.store_feed_items(feed, url)] == ["12", "34"]
    with pytest.raises(ValueError, match="feed_identity_mismatch"):
        dd.store_feed_items(feed, URL)


def test_eligible_rating_and_rank_survive_partial_harvest_and_parser(tmp_path, monkeypatch):
    props = apollo()
    feed = props["additionalPlatformProps"]["apolloCacheData"][0]["data"]["storepageFeed"]
    feed["storeHeader"]["ratings"] = dict(averageRating=4.1, numRatings=34215,
                                         numRatingsDisplayString="(30k+)")
    browser = Browser(extract(props, text="Pie\n$8.50+\n•\n96% (1,230)\n#2 Most liked"))
    items, discovery = dd.collect_items(browser, "tab")
    assert items[0]["featured_rank"] == 2
    assert items[0]["shelf_positions"] == {"Most Ordered": 1}
    assert items[0]["feedback_source"] == "doordash.apollo.menu_card"
    assert items[0]["like_review_count_text"] == "1,230"
    assert items[0]["like_review_count_kind"] == "exact"
    assert items[0]["feedback_observed_at"].endswith("Z")
    assert discovery["restaurant"]["rating_count"] == 34215
    assert discovery["restaurant"]["rating_count_text"] == "(30k+)"
    assert discovery["restaurant"]["rating_count_kind"] == "exact"

    src, dst = tmp_path/"harvest.json", tmp_path/"parsed.json"
    dd.write_harvest(src, URL, "42", [], selected_items=[], discovery=discovery,
                     selection={}, finished=False, item_feedback=dd.card_feedback(items))
    monkeypatch.setattr("sys.argv", ["parse", str(src), str(dst)])
    parser.main()
    parsed = json.loads(dst.read_text())
    assert parsed["restaurant"]["rating"] == 4.1
    assert parsed["item_feedback"]["12"]["like_review_count"] == 1230
    assert parsed["item_feedback"]["12"]["featured_rank"] == 2
    assert parsed["menu_sections"] == []  # no made-up option pages or prices


def test_mosaic_falls_back_to_header_and_ignores_ambiguous_rank():
    browser = Browser(extract(mosaic(), text="Pie\n$8.50+\n#3 Most liked"), mosaic_count=1)
    browser.state["store_rating"] = {"score": "4.4", "count": "4k+"}
    items, discovery = dd.collect_items(browser, "tab")
    assert discovery["restaurant"]["rating_count_kind"] == "lower_bound"
    assert discovery["restaurant"]["rating_count"] == 4000
    assert items[0]["feedback_source"] == "doordash.mosaic.menu_card"
    assert items[0]["featured_rank"] == 3
    assert "featured_rank" not in items[1]
    alike = json.loads(json.dumps(mosaic()).replace("Special", "Pie"))
    blocks = alike["initialReactQueryState"]["queries"][1]["state"]["data"]["mosaic_page_response"]["components"]
    blocks[0]["content"]["elements"][0]["data"]["items.children"][0]["data"]["price-slot.children"] = [
        {"data": {"dollar.content": "8", "cent.content": "50+"}}]
    assert all("featured_rank" not in it for it in dd.store_feed_items(
        extract(alike, text="Pie\n$8.50+\n#3 Most liked"), URL))


def test_discovery_replay_is_branch_and_menu_bound(tmp_path, monkeypatch):
    src, dst = tmp_path / "harvest.json", tmp_path / "parsed.json"
    sidecar = dd.discovery_checkpoint_path(src)
    src.write_text(json.dumps(dict(store_id="42", source_url=URL, items=[
        dict(item_id="OLD", name="Old dish", like_percent=80, like_review_count=20)])))
    items, discovery = dd.collect_items(Browser(extract(apollo())), "tab")
    monkeypatch.setattr("sys.argv", ["parse", str(src), str(dst), "--ratings", str(sidecar)])
    for store, url in [("43", URL), ("42", URL.replace("78", "99"))]:
        dd.write_discovery_checkpoint(sidecar, store_url=url, store_id=store,
                                      items=items, discovery=discovery, state="complete")
        with pytest.raises(ValueError, match="complete DoorDash discovery"):
            parser.main()
    assert not dst.exists()
    dd.write_discovery_checkpoint(sidecar, store_url=URL, store_id="42",
                                  items=items, discovery=discovery, state="complete")
    parser.main()
    result = json.loads(dst.read_text())
    assert set(result["item_feedback"]) == {"12"}
    assert result["item_feedback"]["12"]["like_percent"] == 96
