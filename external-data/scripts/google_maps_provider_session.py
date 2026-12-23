"""One listing investigation in a verified, worker-owned Google Search tab."""
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import google_provider_discovery as d
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from discovery_storefronts import PROVIDER_FAMILIES
from menu_browser_interactions import poll_until
from menu_capture_storage import atomic_json, atomic_write

EXCLUDED_RESULTS = {'permanently_closed', 'temporarily_closed', 'resolution_failed'}
DIAGNOSTIC_RESULTS = {'resolution_failed', 'chooser_did_not_open'}
DELIVERY_PAGE_TWO_MIN_PROVIDERS = 3


def event(kind, **values):
    print(json.dumps({'event': kind, **values}), flush=True)


class StaticClient(CamoufoxRestClient):
    def health(self):
        response = requests.get(self.server + '/health', timeout=10)
        response.raise_for_status()
        health = response.json()
        if health.get('backend') != 'official-camoufox' or health.get('headless') is not True:
            raise RuntimeError('Official headless Camoufox REST required')
        return True

    def verify_proxy_egress(self, tab, direct_ip):
        observed = super().verify_proxy_egress(tab, direct_ip)
        if ipaddress.ip_address(observed) != ipaddress.ip_address(self.proxy['host']):
            raise ProxyVerificationError('Browser IP differs from assigned static endpoint')
        self.egress_evidence['assigned_endpoint_matched'] = True
        event('verified_egress', profile=self.user_id)
        return observed


def close_current_chooser(tab):
    _, snap = tab.snapshot()
    if not d.dialog_links(snap):
        return True
    close_ref = d.find_button(snap, 'Close')
    if close_ref:
        tab.click(close_ref)
    else:
        tab.press('Escape')
    d.pause(d.ACTION_PAUSE_RANGE, 'close prior chooser')
    return poll_until(tab.snapshot, ready=lambda value: not d.dialog_links(value[1])).ready


def is_retained_action_failure(error):
    return '/click' in str(error) and any(code in str(error) for code in ('HTTP 409', 'HTTP 504'))


def is_google_challenge(url, snapshot):
    return d.is_google_url(url) and d.is_bot_check(url, snapshot)


def matches_search_page(url, query, page):
    parts = urlsplit(url)
    params = parse_qs(parts.query)
    actual = ' '.join(params.get('q', [''])[0].casefold().split())
    return (parts.scheme == 'https' and parts.hostname in {'google.com', 'www.google.com'}
            and parts.path == '/search' and actual == ' '.join(query.casefold().split())
            and params.get('start', ['0']) == [str(10 * (page - 1))])


def pagination_queries(query, snapshot, location_suffix):
    """Google can expand a name on page two (e.g. Dearborn Hgts. to Dearborn Heights.)."""
    queries = {query}
    notice = re.search(r'- text: (?:These are results for|Showing results for)\s*\n\s*- button "([^"\n]+)"'
                       r'.{0,1500}?- text: Search instead for\s*\n\s*- button "([^"\n]+)"', snapshot, re.S)
    if notice and location_suffix and notice[2].casefold() == query.casefold():
        suggested = notice[1]
        if suggested.casefold().endswith(' ' + location_suffix.casefold()):
            queries.add(suggested)
    return queries


def delivery_result_providers(entry, snapshot):
    """Count distinct ordering families visible in the restaurant's organic result cards."""
    city = entry.get('city', '')
    rows = d.organic_provider_observations(snapshot, entry['name'], city=city, street=entry.get('street', ''),
                                          require_opaque_location=False, ordering_leads=True)
    return sorted({PROVIDER_FAMILIES.get(row['platform'], row['platform']) for row in rows
                   if row['method'] == 'google_organic_result'
                   and (row.get('identity') or d.organic_result_name_matches(entry['name'], row['title'], city))})


def read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


class DiscoverySession:
    """Configure the legacy parser inside a dedicated worker process."""
    def __init__(self, server, profile, proxy, job):
        self.client = StaticClient(server, profile, proxy, geo_mode='explicit-wins')
        self.tab = d.Tab()
        self.job = job
        self.current = None
        self.client.health()
        if self.client.current_tab():
            raise RuntimeError('Assigned browser profile already has an open tab')
        d.USER_ID, d.CAMOFOX = profile, server
        d.open_tab = lambda url: self.client.open_tab(url, d.REGION_LAT, d.REGION_LON, 'America/Detroit')
        d.wait_out_bot_check = self.require_manual_check
        d.inspect_first_party_site = self.inspect_first_party_site

    def external_timeout_url(self, tab):
        # The tab registry can identify the destination even when the renderer hangs.
        url = tab.current_url()
        if is_google_challenge(url, ''):
            self.require_manual_check(tab)
        return d.external_url(url)

    def inspect_first_party_site(self, tab, url, *, observe=None):
        try:
            landing = d.visit_external_link(tab, url, report_snapshot_timeout=True)
            reached_site = bool(landing[0])
            if not reached_site:
                landing = tab.snapshot()  # Check for a Google challenge or a failed handoff.
        except d.SnapshotTimeout:
            if not self.external_timeout_url(tab):
                raise
            try:
                landing = tab.snapshot()
                reached_site = bool(d.external_url(landing[0]))
            except d.SnapshotTimeout:
                landed = self.external_timeout_url(tab)
                if not landed:
                    raise
                self.incomplete_websites.append({'label': 'Restaurant website', 'result': 'incomplete',
                    'reason': 'snapshot_timeout', 'requested_url': url, 'landed_url': landed, 'snapshot_attempts': 2})
                event('merchant_website_incomplete', restaurant=self.current['name'], host=d.domain_of(landed))
                return False, '', ''
        # Classify and extract from the same snapshot that we save.
        resolved_url, snap = self.evidence('first-party', observed=landing)
        if not d.external_url(resolved_url):
            return False, '', ''
        content = d.readable_merchant_content(resolved_url, snap)
        if content is None:
            self.debug_screenshot('merchant-verification')
            reason = ('cloudflare_verification' if 'cloudflare' in snap.casefold()
                      and 'performing security verification' in snap.casefold() else 'verification')
            self.blocked_sites.append({'label': 'Restaurant website', 'result': 'incomplete',
                                       'reason': reason, 'requested_url': url, 'landed_url': resolved_url,
                                       'evidence': str(Path('jobs') / self.job.name / self.evidence_paths[-1])})
            return False, '', ''
        if not reached_site:
            return False, '', ''
        scoped = d.merchant_branch_content(content, self.current)
        result = d.first_party_ordering(resolved_url, scoped)
        if observe and observe(resolved_url, content, result) is False:
            return False, '', ''
        mentioned = d.organic_platforms(scoped, self.current['name'], city=self.current['city'], street=self.current['street'], merchant_page=True)
        self.site_platforms.update(p for p in mentioned if p != 'Owner' or result[1] == 'Owner')
        return result

    def finish_sources(self, entry, panel, search_url, record, followups, alternate_panels=(), organic_pages=()):
        # Verify Google provider links while the browser is still responsive.
        # The merchant site is the final optional navigation for the listing.
        followups.finish(self.tab, entry, record)
        pages = [(search_url, panel), *alternate_panels]
        if followups.pending_homepage:
            website, via, search_url = followups.pending_homepage
        else:
            website, via = d.business_website_candidate(panel, entry['name'], page_url=search_url,
                                                       catalog_website=entry.get('website', ''))
            if via != 'google_sidebar':
                for other_url, other_panel in pages[1:]:
                    link, source = d.business_website_candidate(other_panel, entry['name'], page_url=other_url,
                                                                catalog_website='')
                    if link and (source == 'google_sidebar' or not website):
                        website, via, search_url = link, source, other_url
                    if via == 'google_sidebar':
                        break
        trusted_website = website if via in {'google_sidebar', 'catalog'} else ''
        if not (trusted_website and followups.apply_homepage(self.tab, entry, record, trusted_website, via, search_url)):
            followups.verify_homepage_candidates(self.tab, entry, record, organic_pages or pages,
                                                tried_website=trusted_website)
        record.platforms = sorted(set(record.platforms) | self.site_platforms)
        followups.apply_observations(record)

    def require_manual_check(self, tab):
        # The caller already saw the challenge. A failed diagnostic read must
        # still leave the listing and profile on hold for the operator.
        try:
            url, snapshot = d.snapshot(tab.tab_id)
            atomic_write(self.directory/'verification.txt', f'# url: {url}\n{snapshot}'.encode())
        except Exception as exc:
            event('verification_evidence_failed', error=type(exc).__name__)
        self.debug_screenshot('google-verification')
        raise d.BotCheckError('Google requested manual verification')

    def debug_screenshot(self, stage):
        """Best-effort image of the page that failed, kept in the expiring local cache."""
        cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home()/'.cache')
        path = cache/'restaurant-menu-search/provider-screenshots'/f'{self.job.name}-{self.directory.name}-{self.sequence}-{stage}.png'
        try:
            atomic_write(path, self.client.screenshot(self.tab.tab_id))
        except Exception as exc:
            event('debug_screenshot_failed', stage=stage, error=type(exc).__name__)
            return None
        event('debug_screenshot', stage=stage, path=str(path))
        return str(path)

    def evidence(self, stage, *, observed=None, diagnostic=False):
        self.sequence += 1
        folder = self.directory / f'{self.sequence}-{stage}'
        folder.mkdir(parents=True, exist_ok=True)
        url, snap = observed if observed is not None else d.snapshot(self.tab.tab_id)
        atomic_write(folder/'snapshot.txt', snap.encode())
        links = [{'text': link.text, 'url': d.canonical_url(link.url) if link.url.startswith('http') else link.url}
                 for link in d.parse_links(snap.splitlines())
                 if link.url.startswith('http') or d.is_google_order_redirect(link.url)]
        errors = []
        try:
            body = self.client.evaluate(self.tab.tab_id, 'document.body.innerText')
            atomic_write(folder/'page.txt', body.encode())
        except Exception as exc:
            errors.append(['page.txt', type(exc).__name__])
        challenge = is_google_challenge(url, snap)
        metadata = {'stage': stage, 'url': url, 'checked_at': d.now(),
                    'listing_id': self.current['id'], 'links': links, 'errors': errors}
        if diagnostic or challenge or errors:
            metadata['debug_screenshot'] = self.debug_screenshot(stage)
        atomic_json(folder/'evidence.json', metadata)
        self.evidence_paths.append(str(folder.relative_to(self.job)))
        if challenge:
            raise d.BotCheckError('Google requested manual verification')
        return url, snap

    def investigate(self, entry):
        self.incomplete_websites = []
        record, surfaces = self._investigate(entry)
        for surface in surfaces:
            if surface.get('reason') == 'no_verified_page_two_control':
                record.note += f' Google did not expose a verified second page for "{surface["query"]}".'
        if self.incomplete_websites:
            record.note += ' Restaurant website timed out; its ordering providers remain unknown.'
            surfaces.extend(self.incomplete_websites)
        surfaces.extend(self.blocked_sites)
        return record, surfaces

    def search_pages(self, entry, surfaces):
        address = ' '.join(part for part in (entry['name'], entry.get('street'), entry.get('city')) if part)

        def verified(query, page, initial):
            def ready(result):
                url, snap = result
                if is_google_challenge(url, snap):
                    self.require_manual_check(self.tab)
                if not matches_search_page(url, query, page):
                    return False
                if page == 2 and any(link.text in {'Page 2', 'Page 2 of results', 'Next'}
                                     and matches_search_page(urljoin(url, link.url), query, 2)
                                     for link in d.parse_links(snap.splitlines())):
                    return False  # Page two URL with the previous page's pagination still rendered.
                return re.search(r'Search Results|About this result|Web results|did not match any documents|no results found',
                                 snap, re.I)
            if ready(initial):
                return initial
            result = poll_until(self.tab.snapshot, ready=ready)
            if not result.ready:
                raise d.SearchSubmissionError(f'Could not verify Google page {page} for {query}')
            return result.value

        for ending in ('order online', 'delivery'):
            query = f'{address} {ending}'
            if ending == 'delivery':
                d.pause(d.SEARCH_PAUSE_RANGE, 'between ordering searches')
            first = d.search_google(self.tab, query)
            first = d.settle_local_panel(self.tab, entry['name'], entry.get('city', ''), *first)
            first = verified(query, 1, first)
            yield query, 1, first
            if ending == 'delivery':
                providers = delivery_result_providers(entry, first[1])
                open_next = len(providers) >= DELIVERY_PAGE_TWO_MIN_PROVIDERS
                surfaces.append({'label': 'Delivery pagination', 'query': query, 'page_one_providers': providers,
                                 'result': 'requested_page_two' if open_next else 'skipped_page_two'})
                if not open_next:
                    continue
            # Refresh native refs after saving the first page. Follow only a link
            # that actually belongs to page two of this query.
            url, snap = verified(query, 1, self.tab.snapshot())
            location = ' '.join(part for part in (entry.get('street'), entry.get('city')) if part)
            allowed = pagination_queries(query, snap, f'{location} {ending}' if location else '')
            links = [link for link in d.parse_links(snap.splitlines())
                     if link.ref and link.text in {'Next', 'Page 2', 'Page 2 of results'}
                     and any(matches_search_page(urljoin(url, link.url), q, 2) for q in allowed)]
            if not links:
                surfaces.append({'label': 'Google search', 'query': query, 'page': 2,
                                 'result': 'unavailable', 'reason': 'no_verified_page_two_control'})
                continue
            link = next((link for link in links if link.text == 'Next'), links[0])
            target = urljoin(url, link.url)
            next_query = parse_qs(urlsplit(target).query)['q'][0]
            d.pause(d.ACTION_PAUSE_RANGE, 'before opening Google page two')
            try:
                self.tab.click(link.ref)
            except RuntimeError as exc:
                if 'stale snapshot reference' not in str(exc).lower():
                    if is_retained_action_failure(exc):
                        raise d.SearchSubmissionError('Could not activate the Google page-two control') from exc
                    raise
                current = self.tab.snapshot()
                if is_google_challenge(*current):
                    self.require_manual_check(self.tab)
                if matches_search_page(current[0], query, 1):
                    self.tab.load(target)
            d.pause(d.ACTION_PAUSE_RANGE, 'Google page two settle')
            yield query, 2, verified(next_query, 2, self.tab.snapshot())

    def _investigate(self, entry):
        self.current = entry
        self.evidence_paths = []
        self.blocked_sites = []
        self.site_platforms = set()
        self.sequence = int(time.time() * 1000)
        self.directory = self.job / entry['file_key']
        d.SNAPSHOT_DIR = self.directory / 'parser'
        surfaces = []
        pages = []
        followups = d.GoogleOrderingLinks(search_results_collected=True)
        try:
            for query, number, page in self.search_pages(entry, surfaces):
                stage = 'google-panel' if not pages else f'{query.rsplit(" ", 1)[-1]}-{number}-google-panel'
                url, snap = self.evidence(stage, observed=page)
                folder = self.evidence_paths[-1]
                surfaces.append({'label': 'Google search', 'query': query, 'page': number,
                                 'result': 'captured', 'evidence': str(Path('jobs')/self.job.name/folder)})
                listings = d.address_matched_organic_listings(entry, snap)
                followups.organic_results(snap, url, entry, matched_listings=listings)
                pages.append((url, snap, folder))
        except d.SearchSubmissionError:
            self.debug_screenshot('search-submission-failed')
            raise

        # Prefer a verified branch with a pickup control. For ties use the most
        # recent page so the browser does not have to reload a previous search.
        candidates = []
        panels = {}
        for url, snap, _ in reversed(pages):
            if d.restaurant_matches_target(entry, snap):
                card = d.matching_location(entry, snap)
                has_order = bool(card.order if card else d.find_order_button(snap))
                candidates.append((has_order, url))
                panels[url] = card.snapshot if card else snap
        for _, url in sorted(candidates, key=lambda candidate: candidate[0], reverse=True):
            resolved = self.tab.snapshot() if pages[-1][0] == url else d.load_result(self.tab, url)
            if is_google_challenge(*resolved):
                self.require_manual_check(self.tab)
            expected = parse_qs(urlsplit(url).query)
            page = 2 if expected.get('start') == ['10'] else 1
            if (not matches_search_page(resolved[0], expected['q'][0], page)
                    or not d.restaurant_matches_target(entry, resolved[1])):
                continue
            record, panel_surfaces = self.inspect_panel(entry, resolved, followups)
            surfaces.extend(panel_surfaces)
            if record.result == 'resolution_failed':
                continue
            if record.result in EXCLUDED_RESULTS:
                return record, surfaces
            card = d.matching_location(entry, resolved[1])
            alternates = ((other_url, panel) for other_url, panel in panels.items() if other_url != url)
            self.finish_sources(entry, card.snapshot if card else resolved[1], resolved[0], record, followups, alternates,
                                [(url, snap) for url, snap, _ in pages])
            if self.blocked_sites:
                record.note += ' First-party human verification prevented inspection; provider coverage is incomplete.'
            for _, saved_snapshot, folder in pages:
                yelp = d.address_matched_yelp_closure(entry, saved_snapshot)
                overview = d.google_overview_closure(entry, saved_snapshot)
                if yelp or overview:
                    surfaces.append({'label': 'Conflicting closure evidence', 'result': 'needs_review',
                                     'yelp': yelp or None,
                                     'google_overview': overview.result if overview else None,
                                     'evidence': str(Path('jobs') / self.job.name / folder)})
            if any(surface.get('label') == 'Conflicting closure evidence' for surface in surfaces):
                record.note += ' Closure evidence conflicts with the Google panel; review operating status.'
            return record, surfaces

        for url, snap, folder in pages:
            evidence_dir = self.job/folder
            if closure := d.panel_closure_with_omitted_direction(entry, snap):
                result, title = closure
                atomic_write(evidence_dir/'google-closure.txt', f'# url: {url}\n{snap}'.encode())
                return d.record_from_directional_closure(entry, *closure), surfaces + [{
                    'label': 'Google closure with corroborated street direction', 'result': result, 'corroborating_title': title}]
            if title := d.address_matched_yelp_closure(entry, snap):
                atomic_write(evidence_dir/'yelp-closure.txt', f'# url: {url}\n{snap}'.encode())
                return d.record_from_yelp_closure(entry, title), surfaces + [{
                    'label': 'Address-matched Yelp closure', 'result': 'permanently_closed', 'title': title}]
            if record := d.google_overview_closure(entry, snap):
                atomic_write(evidence_dir/'google-overview-closure.txt', f'# url: {url}\n{snap}'.encode())
                return record, surfaces + [{'label': 'Address-matched Google AI Overview closure',
                                            'result': record.result, 'note': record.note}]
        record = d.Record(name=entry['name'], city=entry['city'], result='resolution_failed',
                          osm_id=entry['id'], checked_at=d.now(), note='Google branch panel unresolved.')
        if not followups.observations:
            self.debug_screenshot('unresolved-panel')
        followups.finish(self.tab, entry, record)
        if record.platforms:
            record.result = 'organic_links_only'
            record.note += ' Branch identified independently from organic results.'
        followups.verify_homepage_candidates(self.tab, entry, record, [(url, snap) for url, snap, _ in pages],
                                            catalog_website=entry.get('website', ''))
        if followups.verified_homepage:
            if record.result == 'resolution_failed':
                record.result = 'merchant_website_only'
                record.note += ' Branch verified independently on its website.'
            record.platforms = sorted(set(record.platforms) | self.site_platforms)
            followups.apply_observations(record)
        return record, surfaces

    def inspect_panel(self, entry, resolved, followups):
        card = d.matching_location(entry, resolved[1])
        if card:
            # Only inspect the ordering picker and website for the matched branch.
            record = d.investigate(self.tab, entry, cached=resolved, followups=followups)
            self.evidence('locations-result', diagnostic=record.result in DIAGNOSTIC_RESULTS)
            receipt = read(d.snapshot_path(entry['name'], entry['city'], 'locations-providers').with_suffix('.json'), {})
            return record, [{'label': 'Locations Order', 'result': record.result,
                             'address': card.address, 'modes': receipt.get('modes', []),
                             'incomplete': receipt.get('incomplete', [])}]
        _, panel = resolved
        primary_failure = None
        try:
            baseline = d.investigate(self.tab, entry, cached=resolved, followups=followups)
        except RuntimeError as exc:
            if not is_retained_action_failure(exc):
                raise
            primary_failure = type(exc).__name__
            baseline = d.Record(name=entry['name'], city=entry['city'],
                result='chooser_did_not_open', osm_id=entry['id'], checked_at=d.now())
            event('primary_chooser_action_incomplete', restaurant=entry['name'])
        self.evidence('primary-result', diagnostic=baseline.result in DIAGNOSTIC_RESULTS)
        if baseline.result in EXCLUDED_RESULTS:
            return baseline, []
        platforms = set(baseline.platforms)
        labels = set(baseline.providers)
        surfaces = []
        original_find = d.find_order_button
        primary = original_find(panel)
        if primary:
            surfaces.append({'label': primary[0], 'result': baseline.result,
                             'action_error_type': primary_failure})
        # Read every ordering surface exposed on the verified panel. One
        # provider/qualifying pair never terminates a restaurant or the run.
        remaining = list(dict.fromkeys(label for label, _ in d.find_buttons(panel)
            if label.strip() in d.DISCOVERY_ORDER_CONTROLS
            and (not primary or label.strip() != primary[0])))
        try:
            for label in remaining:
                if not close_current_chooser(self.tab):
                    surfaces.append({'label': label, 'result': 'prior_chooser_remained_open'})
                    break
                url, snap = self.tab.snapshot()
                if not d.is_google_url(url):
                    url, snap = d.load_result(self.tab, resolved[0])
                if not d.restaurant_matches_target(entry, snap):
                    surfaces.append({'label': label, 'result': 'panel_not_available'})
                    continue
                ref = d.find_button(snap, label)
                if not ref:
                    surfaces.append({'label': label, 'result': 'control_not_available'})
                    continue
                d.find_order_button = lambda _snapshot, selected=(label, ref): selected
                try:
                    extra = d.investigate(self.tab, entry, cached=(url, snap), followups=followups)
                except RuntimeError as exc:
                    if not is_retained_action_failure(exc):
                        raise
                    surfaces.append({'label': label, 'result': 'action_incomplete',
                                     'error_type': type(exc).__name__})
                    self.evidence('additional-chooser-error', diagnostic=True)
                    event('additional_chooser_action_incomplete', restaurant=entry['name'], surface=label)
                    break
                self.evidence('additional-chooser', diagnostic=extra.result in DIAGNOSTIC_RESULTS)
                platforms.update(extra.platforms)
                labels.update(extra.providers)
                surfaces.append({'label': label, 'result': extra.result})
                if not baseline.pos and extra.pos:
                    baseline.pos, baseline.pos_url = extra.pos, extra.pos_url
                    baseline.pos_identified = extra.pos_identified
                if not baseline.doordash_url and extra.doordash_url:
                    baseline.doordash_url = extra.doordash_url
        finally:
            d.find_order_button = original_find
        baseline.platforms = sorted(platforms)
        baseline.providers = sorted(labels)
        observed = [surface for surface in surfaces
                    if surface['result'] in {'pickup_chooser', 'order_online_chooser'}]
        if observed and baseline.result not in {'pickup_chooser', 'order_online_chooser'}:
            baseline.result = observed[0]['result']
        baseline.note = ('Provider observations combine Google organic results, attempted exposed '
                         'ordering surfaces and first-party links. ')
        if observed:
            baseline.note += 'Observed chooser surfaces: ' + ', '.join(s['label'] for s in observed) + '. '
        baseline.note += 'Observed presence only; unobserved providers and full coverage remain unknown.'
        return baseline, surfaces
