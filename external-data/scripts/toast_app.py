"""Public toast.app ordering pages for shallow pickup inventories."""
from collections import Counter
import json
import re
from urllib.parse import urlsplit, parse_qs
from uuid import UUID


def order_slug(url, *, listing=False):
    """Only accept a direct restaurant listing or its own Order online link."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "toast.app":
        return None
    match = re.fullmatch(r"/r/([a-zA-Z0-9_-][a-zA-Z0-9_.-]*)" +
                         (r"(?:/order)?" if listing else "/order") + "/?", parts.path)
    if not match or parse_qs(parts.query, keep_blank_values=True).get("diningOption", ["takeout"]) != ["takeout"]:
        return None
    return match[1]


def order_url(url):
    slug = order_slug(url, listing=True)
    return f"https://toast.app/r/{slug}/order" if slug else None


# Keep public menu evidence only. Do not archive the entire ordering state.
# Read the pickup controls and the catalog in the same frame as the cards.
APP_EVIDENCE_JS = r"""(() => {
  if (location.hostname !== 'toast.app') return {};
  const selected = document.querySelector('button.toggle-option[aria-pressed=true]');
  const pickup = Boolean(document.querySelector('[data-testid="pickup-summary"]'))
    && !document.querySelector('[data-testid="delivery-summary"]')
    && (!selected || /^pick\s*up$/i.test(selected.textContent.trim()));
  const pages = [];
  for (const [key, page] of Object.entries(state?.ROOT_QUERY || {})) {
    if (!key.startsWith('paginatedMenuItems:')) continue;
    const menus = (page?.menus || []).map(ref => {
      const menu = state[ref.__ref];
      if (!menu || menu.__typename !== 'Menu' || ref.__ref !== 'Menu:' + menu.id) return null;
      return {id:menu.id, name:menu.name, groups:menu.groups.map(group => ({
        guid:group.guid, name:group.name, items:group.items.map(item => ({
          guid:item.guid, name:item.name, out_of_stock:item.outOfStock,
          has_modifiers:item.hasModifiers, default_modifiers_price:item.defaultModifiersPrice
        }))
      }))};
    });
    const result = {key, count:page?.count, total:page?.totalCount, menus};
    // Toast counts placements by menu and section independently of the
    // rendered cards. Keep this small index for diagnosing short results.
    if (result.count < result.total && Array.isArray(page.groupings)) {
      result.groupings = page.groupings.map(m => ({
        guid:m?.guid, name:m?.name, item_count:m?.itemCount,
        children:Array.isArray(m?.children) ? m.children.map(g => ({
          guid:g?.guid, name:g?.name, item_count:g?.itemCount,
          nested:!Array.isArray(g?.children) || g.children.length > 0
        })) : null
      }));
    }
    pages.push(result);
  }
  const delivery = Boolean(document.querySelector('[data-testid="delivery-summary"]'))
    || Boolean(selected && /delivery/i.test(selected.textContent));
  const toast_app = {pickup, delivery, pages};
  // Keep only whole, visible notices, never the rest of the page.
  if (!cards.length) {
    const lines = (document.body?.innerText || '').split(/\r?\n/)
      .map(line => line.trim().replace(/\s+/g,' '));
    const notice = lines.find(line => /^menu items unavailable[.!]?$/i.test(line));
    const missing = lines.find(line => /^we can['’]t find that page[.!]?$/i.test(line));
    if (notice) toast_app.menu_notice = notice;
    if (missing) toast_app.page_notice = missing;
  }
  return {toast_app};
})()"""


def missing_page_notice(snapshot):
    """Recognize Toast's missing order page, which has no restaurant GUID."""
    app = snapshot.get("toast_app") or {}
    signature = snapshot.get("signature") or {}
    if (not order_slug(snapshot["source_url"]) or snapshot.get("cards") != []
            or snapshot.get("restaurants") != [] or app.get("pages") != []
            or app.get("pickup") or app.get("delivery") or app.get("menu_notice")
            or signature.get("hasItemCard") is not False or signature.get("hasFulfillmentPanel") is not False):
        return None
    notice = app.get("page_notice")
    if isinstance(notice, str) and re.fullmatch(r"we can['’]t find that page[.!]?", notice, re.I):
        return notice
    # Older captures saved the page title but not the visible heading.
    title = signature.get("title")
    if isinstance(title, str) and title.strip().casefold() == "page not found | toast local":
        return title.strip()
    return None


def _id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("invalid_toast_app_id")
    return value


def is_shelf(card):
    # A merchant can also create a real category named Featured Items.
    return card.get("section_id") is None and (card.get("section") or "").strip().casefold() == "featured items"


def section_shortfalls(page):
    """Localize count discrepancies using Toast's separate menu grouping index.

    A short group must be flat. Nested siblings can account for their own
    exact totals, but cannot localize a shortfall within a nested section.
    """
    def index(rows):
        by_id = {r["guid"]: r for r in rows}
        if len(by_id) != len(rows):
            raise ValueError("duplicate grouping")
        return by_id

    gaps = []
    try:
        menus = index(page["groupings"])
        total = count = 0
        for menu in page["menus"]:
            head = menus.pop(menu["id"])
            if menu["name"] != head["name"] or type(head["item_count"]) is not int:
                return []
            groups = index(head["children"])
            subtotal = 0
            for section in menu["groups"]:
                group = groups.pop(section["guid"])
                declared, shown = group["item_count"], len(section["items"])
                if (type(group["nested"]) is not bool or group["name"] != section["name"]
                        or type(declared) is not int or declared < shown or not shown):
                    return []
                if declared > shown:
                    if group["nested"]:
                        return []
                    gaps.append(dict(menu=menu["name"], section=section["name"], section_id=section["guid"],
                                     reported=declared, shown=shown))
                subtotal += declared
                count += shown
            if groups or subtotal != head["item_count"]:
                return []
            total += subtotal
        if menus or total != page["total"] or count != page["count"]:
            return []
    except (KeyError, TypeError, ValueError):
        return []
    return gaps


def _query(page, guid):
    prefix = "paginatedMenuItems:"
    if not page["key"].startswith(prefix):
        raise ValueError("unexpected_toast_menu_query")
    query = json.loads(page["key"][len(prefix):])["input"]
    if (query["restaurantGuid"] != guid or query["offset"] != 0
            or query.get("filters") or query.get("slug") or query.get("respectAvailability") is not True):
        raise ValueError("toast_app_menu_query_mismatch")
    return query


def structure(snapshot):
    """Build the same category evidence as JSON-LD from the branch's embedded catalog."""
    slug = order_slug(snapshot["source_url"])
    app = snapshot["toast_app"]
    if not slug or app.get("pickup") is not True or app.get("delivery"):
        raise ValueError("toast_app_pickup_unverified")
    return catalog_structure(snapshot)


def catalog_structure(snapshot):
    """Verify a public menu independently of the active ordering mode."""
    slug = order_slug(snapshot["source_url"])
    if not slug:
        raise ValueError("invalid_toast_app_url")
    app = snapshot["toast_app"]
    guid, = {_id(r["guid"]) for r in snapshot["restaurants"] if r.get("short_url") == slug}
    pages = app["pages"]
    if len(pages) not in (1, 2):
        raise ValueError("toast_app_ambiguous_catalog")
    page = pages[0]
    query = _query(page, guid)
    if len(pages) == 2:
        # A closed store can include both the next pickup slot and a default
        # query. Treat them as one only when the underlying menus agree.
        other = _query(pages[1], guid)
        if (bool(query.pop("dateTime", None)) == bool(other.pop("dateTime", None))
                or query != other or any(page[k] != pages[1][k] for k in ("count", "total", "menus"))):
            raise ValueError("toast_app_ambiguous_catalog")
    groups, sections, details = {}, {}, {}
    expected = Counter()
    for menu in page["menus"]:
        menu_id = _id(menu["id"])
        for group in menu["groups"]:
            section_id = _id(group["guid"])
            category = {"group_id": section_id, "name": group["name"]}
            section = sections.setdefault(section_id, {**category, "item_ids": []})
            if section["name"] != group["name"]:
                raise ValueError("toast_app_category_mismatch")
            for item in group["items"]:
                item_id = _id(item["guid"])
                groups.setdefault(item_id, []).append(category)
                section["item_ids"].append(item_id)
                expected[section_id, item_id] += 1
                details[section_id, item_id] = {
                    "menu_id": menu_id, "menu_name": menu["name"], "is_sold_out": item.get("out_of_stock"),
                    "has_modifiers": item.get("has_modifiers"),
                    "default_modifiers_price": item.get("default_modifiers_price"),
                }
    issues = []
    if not expected or not (page["count"] == page["total"] == sum(expected.values())):
        issues.append("toast_app_partial_catalog")
    actual = Counter((c.get("section_id"), c.get("item_id")) for c in snapshot["cards"] if not is_shelf(c))
    if actual != expected:
        issues.append("toast_app_placement_mismatch")
    return {"item_groups": groups, "sections": list(sections.values()), "matching_roots": 1,
            "issues": issues, "details": details, "restaurant_guid": guid}
