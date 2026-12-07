"""Review ordering leads in saved Maps-discovery evidence without visiting any sites."""
import json
import re

from google_maps_provider_session import d


ORDER_LABEL = re.compile(
    r'(?:order online|online ordering|order now|order ahead|start (?:an? |your )?order|order (?:pickup|delivery))'
    r'(?: for (?:pickup|delivery|takeout|carryout))?(?: (?:and|or|&) (?:pickup|delivery))?[!.]?', re.I)


def website_host(url):
    try:
        return d.domain_of(url)
    except ValueError:
        return ''


def ordering_sitelinks(text, website):
    """Return link titles from the catalog website's own Google sitelink group."""
    host = website_host(website)
    if (not host or d.is_google_url(website) or d.match_domain(website, d.POS_DOMAINS)
            or d.match_domain(website, d.MARKETPLACE_DOMAINS)
            or any(host == site or host.endswith('.' + site) for site in d.NOT_OWN_SITE)):
        return []

    labels = []
    for group in re.split(r'^Web Result with Site Links$', text, flags=re.M)[1:]:
        footer = re.search(r'^More results from ([\w.-]+)[^\S\n]*»\s*$', group, re.M)
        if not footer or d.domain_of('https://' + footer[1]) != host:
            continue
        group = group[:footer.start()]
        breadcrumbs = list(re.finditer(r'^https?://\S+[^\n]*$', group, re.M))
        if len(breadcrumbs) != 1 or website_host(breadcrumbs[0][0].split()[0]) != host:
            continue
        # The first paragraph starts with the main result's snippet. Each
        # sitelink then has a title and a snippet, separated from the next pair
        # by a blank line. Only a title is evidence of an ordering link.
        paragraphs = re.split(r'\n[ \t]*\n', group[breadcrumbs[0].end():].strip())
        for index, paragraph in enumerate(paragraphs):
            lines = paragraph.splitlines()
            if index == 0:
                lines = lines[1:]
            if len(lines) != 2:
                continue
            title = lines[0].strip()
            if re.search(r'\bgift cards?\b|\bmerchandise\b', title, re.I):
                continue
            if any(ORDER_LABEL.fullmatch(part.strip()) for part in re.split(r'[|–—]| - ', title)):
                if title not in labels:
                    labels.append(title)
    return labels


def ordering_review(workspace, catalog, receipts, issues):
    """Join completed receipts to their saved page text and any verified checkout issue."""
    websites = {}
    if catalog.is_file():
        with catalog.open() as source:
            for line in source:
                if line.strip():
                    row = json.loads(line)
                    websites[row['listing_id']] = row.get('website') or ''
    failures = {issue['restaurant_id']: issue for issue in issues
                if issue['type'] == 'ordering_link_unavailable'
                and issue['verification_status'] in {'confirmed_live_by_agent', 'confirmed_live_by_user'}
                and issue['issue_status'] in {'needs_review', 'potential_cleanup', 'confirmed_error'}}
    rows = []
    for receipt in receipts:
        listing, record = receipt['listing'], receipt['record']
        website = listing.get('website') or websites.get(listing['id'], '')
        issue = failures.get(listing['id'])
        labels, evidence = [], None
        if website and record['result'] not in {'permanently_closed', 'temporarily_closed', 'resolution_failed'}:
            for folder in receipt['evidence']:
                if not folder.endswith('-google-panel'):
                    continue
                path = workspace/folder/'page.txt'
                if path.is_file():
                    labels = ordering_sitelinks(path.read_text(), website)
                    if labels:
                        evidence = str(path.relative_to(workspace))
                        break
        if labels or issue:
            rows.append({'listing_id': listing['id'], 'name': listing['name'], 'address': listing['address'],
                         'website': website, 'sitelinks': labels, 'evidence': evidence,
                         'platforms_in_discovery': record['platforms'],
                         'checkout_status': 'unavailable_at_check' if issue else 'unverified',
                         'checkout_url': issue.get('evidence', {}).get('ordering_url') if issue else None,
                         'checkout_issue': issue['id'] if issue else None})
    return sorted(rows, key=lambda row: (row['name'].casefold(), row['listing_id']))
