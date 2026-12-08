"""One listing investigation in a verified, worker-owned Google Search tab."""
from html import unescape
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import google_provider_discovery as d
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import poll_until
from menu_capture_storage import atomic_json, atomic_write

EXCLUDED_RESULTS = {'permanently_closed', 'temporarily_closed', 'resolution_failed'}
DIAGNOSTIC_RESULTS = {'resolution_failed', 'chooser_did_not_open'}


def event(kind, **values):
    print(json.dumps({'event': kind, **values}), flush=True)


def provider_urls(markup):
    urls = set()
    for url in re.findall(r'https?://[^\s<>"\x27\\]+', unescape(markup)):
        try:
            if d.ordering_platform(url):
                urls.add(url)
        except ValueError:
            continue
    return sorted(urls)


class StaticClient(CamoufoxRestClient):
    def verify_proxy_egress(self, tab, direct_ip):
        observed = super().verify_proxy_egress(tab, direct_ip)
        if ipaddress.ip_address(observed) != ipaddress.ip_address(self.proxy['host']):
            raise ProxyVerificationError('Browser IP differs from assigned static endpoint')
        self.egress_evidence['assigned_endpoint_matched'] = True
        event('verified_egress', profile=self.user_id)
        return observed


def read_ready_chooser(tab, ref):
    """Click once, then wait for semantic provider readiness using shared bounds."""
    tab.click(ref)
    d.pause(d.ACTION_PAUSE_RANGE, 'chooser render')
    def links(value):
        url, snap = value
        if is_google_challenge(url, snap):
            d.wait_out_bot_check(tab)
        return [link for link in d.ordering_provider_links(url, snap)
                if link.url.startswith(('https://', 'http://')) or d.is_google_order_redirect(link.url)]
    result = poll_until(tab.snapshot, ready=lambda value: bool(links(value)))
    return links(result.value), result.value[1]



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


def read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


class DiscoverySession:
    """Configure the legacy parser inside a dedicated worker process."""
    def __init__(self, server, profile, proxy, job):
        self.client = StaticClient(server, profile, proxy, geo_mode='explicit-wins')
        self.tab = d.Tab()
        self.job = job
        self.current = None
        if self.client.current_tab():
            raise RuntimeError('Assigned browser profile already has an open tab')
        d.USER_ID, d.CAMOFOX = profile, server
        d.open_tab = lambda url: self.client.open_tab(url, d.REGION_LAT, d.REGION_LON, 'America/Detroit')
        d.read_chooser = read_ready_chooser
        d.wait_out_bot_check = self.require_manual_check
        d.inspect_first_party_site = self.inspect_first_party_site

    def inspect_first_party_site(self, tab, url, *, observe=None):
        landing = d.visit_external_link(tab, url)
        self.inspected_sites.append(url)
        # Classify and extract from the same snapshot that we save.
        resolved_url, snap = self.evidence('first-party', observed=landing if landing[0] else None)
        if not d.external_url(resolved_url):
            return False, '', ''
        content = d.readable_merchant_content(resolved_url, snap)
        if content is None:
            self.debug_screenshot('merchant-verification')
            self.blocked_sites.append({'url': resolved_url, 'reason': 'first-party verification'})
            return False, '', ''
        if not landing[0]:
            return False, '', ''
        scoped = d.merchant_branch_content(content, self.current)
        result = d.first_party_ordering(resolved_url, scoped)
        mentioned = d.organic_platforms(scoped, self.current['name'], city=self.current['city'], street=self.current['street'])
        self.site_platforms.update(p for p in mentioned if p != 'Owner' or result[1] == 'Owner')
        if observe:
            observe(resolved_url, content, result)
        return result

    def inspect_website(self, entry, panel, search_url, record, followups):
        website, via = d.business_website_candidate(panel, entry['name'], page_url=search_url,
                                                    catalog_website=entry.get('website', ''))
        if website and website not in self.inspected_sites:
            takes_orders, platform, order_url = followups.merchant_homepage(self.tab, entry, website, via, search_url)
            if takes_orders:
                provider = platform or d.provider_key(d.domain_of(order_url))
                record.platforms = sorted(set(record.platforms) | {provider})
                record.providers = sorted(set(record.providers) | {provider})
                if not record.pos or platform:
                    record.pos, record.pos_url = provider, d.canonical_url(order_url)
                    record.pos_identified = platform in d.DIRECT_PROVIDERS
        record.platforms = sorted(set(record.platforms) | self.site_platforms)

    def require_manual_check(self, tab):
        url, snapshot = d.snapshot(tab.tab_id)
        atomic_write(self.directory/'verification.txt', f'# url: {url}\n{snapshot}'.encode())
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
        if stage == 'google-panel' and d.is_google_url(url):
            try:
                self.embedded = provider_urls(self.client.evaluate(self.tab.tab_id, 'document.documentElement.outerHTML'))
                atomic_json(folder/'provider-urls.json', self.embedded)
            except Exception as exc:
                errors.append(['provider-urls.json', type(exc).__name__])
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
        self.current = entry
        self.evidence_paths = []
        self.inspected_sites = []
        self.blocked_sites = []
        self.site_platforms = set()
        self.sequence = int(time.time() * 1000)
        self.directory = self.job / entry['file_key']
        d.SNAPSHOT_DIR = self.directory / 'parser'
        self.embedded = []
        unresolved_searches = []
        try:
            resolved = d.resolve_restaurant(self.tab, entry, unresolved_searches)
        except d.SearchSubmissionError:
            self.debug_screenshot('search-submission-failed')
            raise
        saved_url, saved_snapshot = self.evidence('google-panel')
        if resolved is None:
            evidence_dir = self.job / self.evidence_paths[-1]
            if d.is_google_url(saved_url):
                unresolved_searches.append((saved_url, saved_snapshot))
            for search_url, search_snapshot in unresolved_searches:
                if closure := d.panel_closure_with_omitted_direction(entry, search_snapshot):
                    result, title = closure
                    atomic_write(evidence_dir / 'google-closure.txt', f'# url: {search_url}\n{search_snapshot}'.encode())
                    return d.record_from_directional_closure(entry, *closure), [{
                        'label': 'Google closure with corroborated street direction',
                        'result': result, 'corroborating_title': title}]
                if title := d.address_matched_yelp_closure(entry, search_snapshot):
                    atomic_write(evidence_dir / 'yelp-closure.txt', f'# url: {search_url}\n{search_snapshot}'.encode())
                    return d.record_from_yelp_closure(entry, title), [{
                        'label': 'Address-matched Yelp closure', 'result': 'permanently_closed', 'title': title}]
                if record := d.google_overview_closure(entry, search_snapshot):
                    atomic_write(evidence_dir / 'google-overview-closure.txt',
                                 f'# url: {search_url}\n{search_snapshot}'.encode())
                    return record, [{'label': 'Address-matched Google AI Overview closure',
                                     'result': record.result, 'note': record.note}]
            listings = d.address_matched_organic_listings(
                entry, saved_snapshot, '\n'.join(self.embedded))
            if recovered := d.verified_organic_fallback(
                    self.tab, entry, saved_snapshot, saved_url, listings):
                return recovered, [{'label':'Verified organic storefront', 'result':recovered.result,
                                    'platforms':recovered.platforms}]
            if listings:
                atomic_json(evidence_dir / 'organic-listing-identity.json', listings)
                return d.record_from_address_matched_listings(entry, listings, search_url=saved_url), [{
                    'label': 'Organic provider listing', 'result': 'organic_links_only',
                    'listings': listings}]
            self.debug_screenshot('unresolved-panel')
            return d.Record(name=entry['name'], city=entry['city'], result='resolution_failed',
                osm_id=entry['id'], checked_at=d.now(), note='Google identity unresolved; providers unknown.'), []
        # Evidence snapshots can replace the REST reference map; never click
        # references from the older resolver snapshot after capturing evidence.
        resolved = self.tab.snapshot()
        followups = d.GoogleOrderingLinks()
        card = d.matching_location(entry, resolved[1])
        if card:
            # Only inspect the ordering picker and website for the matched branch.
            record = d.investigate(self.tab, entry, cached=resolved, followups=followups)
            self.evidence('locations-result', diagnostic=record.result in DIAGNOSTIC_RESULTS)
            receipt = read(d.snapshot_path(entry['name'], entry['city'], 'locations-providers').with_suffix('.json'), {})
            if record.result not in EXCLUDED_RESULTS:
                self.inspect_website(entry, card.snapshot, resolved[0], record, followups)
                followups.finish(self.tab, entry, record)
            return record, [{'label': 'Locations Order', 'result': record.result,
                             'address': card.address, 'modes': receipt.get('modes', []),
                             'incomplete': receipt.get('incomplete', [])}]
        if not d.restaurant_matches_target(entry, resolved[1]):
            resolved = d.settle_local_panel(self.tab, entry['name'], entry['city'], *resolved)
            if not d.restaurant_matches_target(entry, resolved[1]):
                self.debug_screenshot('panel-changed')
                return d.Record(name=entry['name'], city=entry['city'], result='resolution_failed',
                    osm_id=entry['id'], checked_at=d.now(),
                    note='Verified panel changed while saving evidence; providers unknown.'), []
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
        # Always retain ALL organic provider observations, including when the
        # legacy classifier returns early after finding DoorDash plus one POS.
        platforms = set(baseline.platforms) | set(d.organic_platforms(panel, entry['name'],
            city=entry.get('city',''), street=entry.get('street','')))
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
            if label.strip() in {'Order pickup', 'Order online', 'Order', 'Order delivery'}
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
        self.inspect_website(entry, panel, resolved[0], baseline, followups)
        followups.finish(self.tab, entry, baseline)
        observed = [surface for surface in surfaces
                    if surface['result'] in {'pickup_chooser', 'order_online_chooser'}]
        if observed and baseline.result not in {'pickup_chooser', 'order_online_chooser'}:
            baseline.result = observed[0]['result']
        baseline.note = ('Provider observations combine Google organic results, attempted exposed '
                         'ordering surfaces and first-party links. ')
        if observed:
            baseline.note += 'Observed chooser surfaces: ' + ', '.join(s['label'] for s in observed) + '. '
        baseline.note += 'Observed presence only; unobserved providers and full coverage remain unknown.'
        if self.blocked_sites:
            baseline.note += ' First-party human verification prevented inspection; provider coverage is incomplete.'
        return baseline, surfaces
