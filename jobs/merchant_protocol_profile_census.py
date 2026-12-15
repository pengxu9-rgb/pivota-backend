"""One-off: what does each merchant domain publish for agentic checkout? Read-only unless `--store`.

For every domain this job asks AT MOST THREE paths, one request at a time,

    GET https://{domain}/robots.txt             asked first; decides whether the next two are sent
    GET https://{domain}/.well-known/ucp        the merchant's UCP profile
    GET https://{domain}/.well-known/acp.json   the merchant's ACP discovery document

and prints one line of facts per domain. Without `--store` it writes nothing anywhere: no database
row, no file. With `--store` it also keeps one row per domain (see STORING below). It
never calls an MCP endpoint, lists tools, builds a cart or a checkout, follows a tracking link or
sends a credential. The only URL builder in this module (`well_known_url`) takes a validated
hostname and one of the three path constants, so no other URL can be requested.

DARK BY DEFAULT. `MERCHANT_PROTOCOL_PROFILE_SWEEP_ENABLED` is read per run. Unset or off, the job
prints one line saying so and exits 0 before it parses arguments, reads a file, connects to the
database, resolves a name or opens a socket.

    MERCHANT_PROTOCOL_PROFILE_SWEEP_ENABLED=on python -m jobs.merchant_protocol_profile_census \
        --domains shop-a.example,shop-b.example --domains-file domains.txt
    MERCHANT_PROTOCOL_PROFILE_SWEEP_ENABLED=on python -m jobs.merchant_protocol_profile_census \
        --from-directory

POPULATION. `--domains` and/or `--domains-file` (one bare hostname per line), OR `--from-directory`:
the distinct domains of the two tables the merchant directory is built from
(`tierb_cart_link_eligibility.shop_domain`, `merchant_purchasability.merchant_domain`), read with
two SELECTs and nothing else, normalized, de-duplicated and sorted. The two sources cannot be
combined. More than 300 domains is refused, whichever source they came from.

REQUEST RULES. https only; no cookies; `Accept: application/json` (`text/plain` for robots.txt);
the crawl lanes' declared User-Agent; no retry; each request is bounded in three parts (resolving
the name at most 5 s, waiting for the pace at most 1 s, the GET itself at most 5 s, so about 11 s
at worst); ONE request at a
time and one per second across the whole run; at most 256 KB of body is read; a well-known body
is parsed only when it is JSON. Before EVERY request the host goes through
`validate_merchant_domain` and `resolves_only_public` (imported from
services/agent_card_issuance, the same guard the merchant-quote lane uses). A redirect is followed
at most once, and only the apex <-> www move of the same registrable domain, over https, on the
same path (`redirect_sibling`, the rule the merchant-door lane applies in
services/merchant_ucp_checkout); the next URL is rebuilt from the host and the path constant, and
the new host goes through both guards. Anything else is recorded as `redirect_refused`.

ROBOTS. The fetched robots.txt is read by the shared RFC 9309 reader `services.robots_rules` (plain
text in, no fetching, linear time), the one crawl_politeness uses: every group naming one of this
crawler's names (PivotaAgent, or PivotaBot, its name before) binds, merged per name, and a path must
be allowed by each; the `*` group decides only when none names us. Among the rules that match a path
the LONGEST pattern wins, and Allow wins a tie.
`*` and a trailing `$` are understood. A Disallow pattern too large to evaluate (over 512
characters, or more than 16 `*` once runs of `*` are collapsed) disallows; such an Allow is
ignored. `robots` in the row is:

    absent       404, 410 or an empty file: nothing to obey, both paths are asked
    ok           read, and it disallows neither path
    disallowed   read, and it disallows at least one path: that path is NOT requested and its
                 column says `robots_disallowed`
    unavailable  anything else (no answer, 5xx, any other status, a refused redirect, an
                 oversize or undecodable file, more rules than this reads): FAIL CLOSED, neither
                 path is requested, both columns say `robots_unavailable` and `err` says why
                 (`robots_<code>`)

When robots.txt was answered by the www sibling (or the apex) after the one redirect, the two
well-known paths are asked on that host directly, so such a shop costs three paced requests, not
six. That host goes through both address guards again before each of those requests.

RUN BOUNDS. One request per second, never two at once. `UCPPROF_PLAN` is printed before the first
request: the number of domains and the most requests they can cost (6 each: three paths, one
redirect hop each). `--deadline-seconds` (default 1500) is measured from the start of the crawl
and checked before every request: once it has passed nothing more is sent, the domain in hand
keeps what was already read and gets `err="deadline"`, every later domain gets a `deadline` row,
and the totals and the done line are still printed (exit 0).

OUTPUT (stdout only; a Cloud Run job's stdout reaches Cloud Logging whatever the log level):

    UCPPROF_PLAN {"domains":n,"max_requests":n,"pace_seconds":1,"deadline_seconds":n}
    UCPPROF_ROW {"d":..,"robots":..,"ucp":..,"ver":..,"supported":[..],
                 "svc":[{"name":..,"transport":..}],"cap":[..],"ph":{handler id: [types]},"keys":n,
                 "acp":..,"acp_ver":..,"acp_cap":[..],"err":..[,"truncated":true]}
    UCPPROF_SUM {"domains":n,"ucp_ok":n,"with_checkout":n,"with_order":n,"with_discount":n,
                 "handlers_accepting_network_token":n,"acp_ok":n,"errors":n,"robots_ok":n,
                 "robots_absent":n,"robots_disallowed":n,"robots_unavailable":n,"deadline":n}
    UCPPROF_DONE

Every list in a row is cut at 32 entries (`"truncated":true` then says so; the totals are counted
before the cut), so one row stays far below the size at which a log line is truncated.

`ucp` / `acp` are the HTTP status, or a short code when no status was read. `err` is null or the
first problem as `robots_<code>` / `ucp_<code>` / `acp_<code>`; a plain non-200 status on a
well-known path (a merchant that publishes nothing answers 404) is not an error. A response body,
an endpoint, a header or a Location is never printed: every string in a row is the domain, a
constant of this module, or a short token that matched a strict pattern (a version date, a
reverse-DNS name, a transport word).

A host whose name does not resolve is `unresolvable`; one that resolves to a non-public address is
`not_public`. Neither is retried on another host.

The two parsers never raise, whatever they are given; a per-domain failure never stops the run.
Profile shapes read: UCP 2026-04-08 and 2026-08-25 (the fields and fallbacks follow the gateway's
`parseMerchantProfile`), ACP discovery 2026-04-17.

STORING (`--store`, off unless the argument is given). After a domain's row is printed, its check
is written to `merchant_agent_checkout_facts` (migration 294) through
`db.merchant_agent_checkout_facts.record_check`: the stored fact ADR-030 D8 and D11 ask for.
`checkout_check` turns the row into one of three outcomes:

    publishes          a readable UCP profile lists `dev.ucp.shopping.checkout`, or a readable ACP
                       discovery document lists `checkout` among its services (an extension of
                       that name does not count)
    does_not_publish   both paths answered cleanly and neither offers checkout (404 and 410 are a
                       clean "publishes nothing")
    unreadable         anything else (robots, a refused redirect, a timeout, 403, 5xx, a body
                       that does not parse, a path the deadline kept from being asked)

Each path also carries its own answer. A path that answered cleanly without checkout loses its own
stored positive at once, even when the other path could not be read and the outcome is therefore
unreadable. A path that could not be read neither loses its positive nor renews it.

BEFORE THE FIRST REQUEST the job checks that the table exists and answers. If it does not
(migration 294 has not been applied, or the database is unreachable) it prints
`UCPPROF_REFUSED store_unavailable` and exits 2 without reading any merchant. A write that fails
later is counted and the run goes on; the run then exits 3. One more line is printed after the
totals, only when storing:

    UCPPROF_STORE {"written":n,"failed":n,"skipped":n,
                   "publishes":n,"does_not_publish":n,"unreadable":n}

`skipped` counts rows with no usable domain. The three outcome counts are of WRITTEN rows.
Without `--store` every line this job prints is what it printed before the option existed.

ON A SCHEDULE TOO (2026-11-28). Besides one-offs, `infra/gcp/setup_merchant_protocol_profile_census_job.sh`
provisions this module as the Cloud Run Job `merchant-protocol-profile-census`, `--from-directory
--store --deadline-seconds 690`, fired at 11:47 UTC on the 1st and 15th so a stored positive is never
near its 30-day age. The job is dark (this module's gate false, trigger paused) until that script is
run with `--enable`. Nothing in this module changes for it. Runbook:
docs/runbooks/merchant_agent_checkout_facts.md.

WOOCOMMERCE (`--woo`, off unless the argument is given; added 2026-12-10). After the two well-known
paths, ONE more path is asked on the same host, under the same robots.txt rule, pace, guards, redirect
rule and size cap:

    GET https://{domain}/wp-json/?_fields=namespaces

the WordPress REST index cut down to its namespace list. Each row then ends with three more keys,
and the totals with four more:

    "wp":..,"woo":..,"wc_ucp":..        UCPPROF_SUM {..,"woo_yes":n,"woo_no":n,"woo_unread":n,"wc_ucp":n}

`woo` is true when the list holds `wc/store/v1` (the WooCommerce Store API), `wc_ucp` when it holds
`wc/ucp/v1` (WooCommerce's own UCP, 11.3+); both are false on a 404/410 (no REST index at the root:
not WordPress, or WordPress with plain permalinks or in a subfolder, so false means "not found here")
and null when the answer settles nothing (robots, 401/403 from a security plugin, a body that does
not parse, the deadline). One more answer is false (added 2026-12-11): a 400 from a host that served
a readable UCP profile at /.well-known/ucp in the same row. A WordPress REST index does not answer
its own root with 400, so these are "not found here" too. A 400 with no readable profile stays null.
`wp` is the status or a short code. The three keys never touch `robots`, `err` or the stored fact.
A domain costs at most 8 requests instead of 6, and the plan line says so. Without `--woo` every
line is what it was before the option existed.

MARKET (`--market <CC>`, off unless the argument is given; added 2026-12-15). Which currency a store
sells in to a visitor from where this job runs. `<CC>` is a market in config/market_registry.json
(`CA`, say); its currency (`CAD`) is the one compared against. After the paths above, under the same
robots.txt rule, pace, guards and no-cookie rule:

    GET https://{domain}/                     the home page, read up to the size cap (a longer page
                                              is cut there and what was read is kept)
    GET https://{domain}/wp-json/wc/store/v1/products?per_page=1&_fields=prices
                                              only with `--woo` and only when the row says woo=true

The home page's one redirect may also go to THIS market's subfolder of the same store (for CA: `/ca`,
`/en-ca`, `/fr-ca`; one or two two-letter parts, the last naming the market, with or without a trailing
slash, asked as the redirect wrote it) on the same host or its www sibling, written in full or as a path
on the same host ("/en-ca/"); nothing else is followed. A subfolder of another market (`/en-us`) is not
asked: `mkt_home` says `redirect_other_market` and `mkt_loc` says where the store sent this visitor.
When the redirect goes to the www sibling (or the apex) and that host's robots.txt was not the one this
row read, its robots.txt is read first (with its one redirect, under the same guards and pace) and must
allow the path; one it cannot read allows nothing (`robots_unavailable`). That read happens at most once
per row; if the sibling's robots.txt redirects back to the first host, that host's file is fetched again
through the redirect. A second redirect is refused (`redirect_refused`) without reading anything about
it, robots.txt included. No
cart, checkout, account or search path is ever asked: Shopify's default robots.txt disallows /cart, so
the cart's currency is never read. Each row ends with nine more keys:

    "mkt_home":..   the home page's status or short code
    "mkt_loc":..    the market subfolder the redirect went to ("en-ca"), else null
    "plat":..       "shopify" when the page sets `Shopify.shop`, "woocommerce" when the Store API
                    answered with a price, else null
    "cur":..        Shopify's `Shopify.currency.active` (what this visitor is charged in), else the
                    Store API product's `currency_code`, else null
    "rate":..       Shopify's `Shopify.currency.rate` as written ("1.0" is the store's own currency;
                    anything else is Shopify's conversion), else null
    "seen":..       Shopify's `Shopify.country`: where Shopify placed this visitor. A run meant to
                    see Canadian prices must run where this says CA
    "page_cur":..   up to 4 distinct `priceCurrency` / `og:price:currency` codes on the page
    "woo_cur":..    the Store API product's `currency_code`, else null
    "mkt":..        "domestic"  `cur` is the market's currency, at Shopify rate 1 or from the Store API
                    "converted" `cur` is the market's currency at another (positive) Shopify rate
                    "other"     `cur` is another currency
                    "unread"    no currency was read, or Shopify's currency is the market's but its rate
                                was not read (missing, not a plain number, or 0), so domestic and
                                converted cannot be told apart

and the totals with seven more: mkt_domestic, mkt_converted, mkt_other, mkt_unread, shopify,
seen_market (rows whose `seen` is the market) and seen_other (a `seen` that is not). The plan line
names the market and its currency, and a domain costs at most 6 more requests (the home page, the
sibling's robots.txt and one Store API product, each with its one hop). None of these keys
touches `robots`, `err` or the stored fact. Without `--market` every line is what it was before.
`--market` is not taken with `--store` (refused before anything is read): it is a measure, and the
storing run's requests stay what they were.

PIN (`--pin-country`, only with `--market`; added 2026-12-15). Shopify places a visitor by its address,
and a cloud job's address is mostly placed elsewhere (a run from a Canadian region was placed in CA on
3 of 255 Shopify rows). With this option the home page is asked as `/?country=<CC>` (and its one hop as
`/en-ca?country=<CC>`), the same `country=` the cart-link preflight pins on every read, so `seen` says
whether the store serves that market rather than where the job's address was placed. robots.txt is asked
about the path WITH its query; nothing else changes (no cookie, no POST, the same pace and request count).
The plan line adds `"pin": "<CC>"`. Without the option every line is what it was before.

Known limits of `--market` (review of 2026-12-15):
  * a one-part subfolder is read as a country (`/ca`), never as a language (`/fr`): a store that sends a
    Canadian visitor to `/fr` is `redirect_other_market`.
  * a subfolder that puts the country first (`/ca-en`, `/ca-fr`) is `redirect_other_market`, and one in
    capitals (`/EN-CA`) is `redirect_refused`. Both are undercounts: such a store's Canadian page is not read.
  * `priceCurrency` is read only as a JSON key, and `og:price:currency` only as a meta tag whose
    `property` (or `name`) and `content` sit next to each other, in either order.

KNOWN LIMITS, deliberately left (review of 2026-11-10):
  * `--from-directory` is the raw content of the two tables, wider than the listed directory (no
    rig, quarantine or operator exclusion is applied); rows carry `d`, so the reader filters.
  * a name lookup that hangs is abandoned after 5 s but its thread is not; many at once would slow
    later lookups into `timeout` rows.
  * `Crawl-delay` is not read (the run's own pace is one request per second, a handful per host),
    and requests are not signed.
  * the address that was checked is not pinned for the connection; https with certificate
    verification leaves a rebound name a connect-time probe, not a read.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import socket
import sys
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import httpx

from services.agent_card_issuance import resolves_only_public, validate_merchant_domain
from services import robots_rules
from services.crawl_identity import DECLARED_USER_AGENT, ROBOTS_PRODUCT_TOKEN, ROBOTS_PRODUCT_TOKENS

FLAG = "MERCHANT_PROTOCOL_PROFILE_SWEEP_ENABLED"

UCP_PATH = "/.well-known/ucp"
ACP_PATH = "/.well-known/acp.json"
ROBOTS_PATH = "/robots.txt"
# Asked only with `--woo`: the WordPress REST index, cut down to its namespace list. A WooCommerce
# store lists `wc/store/v1` (the Store API) there; one with WooCommerce's own UCP on lists `wc/ucp/v1`.
WP_JSON_PATH = "/wp-json/?_fields=namespaces"
# Asked only with `--market`: the home page, and (with `--woo`, on a store that lists the Store API) one
# product's prices from the WooCommerce Store API.
HOME_PATH = "/"
WOO_PRICES_PATH = "/wp-json/wc/store/v1/products?per_page=1&_fields=prices"
# The home page is not here: only `home_url` builds it, so this builder still refuses "/".
_PATHS = frozenset({ROBOTS_PATH, UCP_PATH, ACP_PATH, WP_JSON_PATH, WOO_PRICES_PATH})

MAX_DOMAINS = 300
MAX_BODY_BYTES = 256 * 1024
REQUEST_TIMEOUT_SECONDS = 5.0
MIN_SECONDS_BETWEEN_REQUESTS = 1.0
MAX_DOMAINS_FILE_BYTES = 1024 * 1024
DEFAULT_DEADLINE_SECONDS = 1500.0
MAX_REQUESTS_PER_DOMAIN = 6  # three paths, and at most one redirect hop on each
MAX_WOO_REQUESTS_PER_DOMAIN = 2  # with --woo: the one more path, and its one redirect hop
MAX_MARKET_REQUESTS_PER_DOMAIN = 6  # with --market: the home page, the sibling's robots.txt and one Store API product, each with its one hop
MAX_PAGE_CURRENCIES = 4
WOO_STORE_NAMESPACE = "wc/store/v1"
WOO_UCP_NAMESPACE = "wc/ucp/v1"
MAX_WP_NAMESPACES = 512
MAX_ROW_LIST = 32
MAX_ROBOTS_PATTERN_CHARS = robots_rules.MAX_PATTERN_CHARS
MAX_ROBOTS_PATTERN_STARS = robots_rules.MAX_PATTERN_STARS
MAX_ROBOTS_RULES = robots_rules.MAX_RULES

USER_AGENT = DECLARED_USER_AGENT
# The product token robots.txt groups are matched on: the name inside the declared User-Agent. The
# whole User-Agent starts with "Mozilla", which is not a name any robots.txt addresses this crawler by.
ROBOTS_TOKEN = ROBOTS_PRODUCT_TOKEN
# Every name a robots.txt may address this crawler by (the declared one, then older ones).
ROBOTS_TOKENS = ROBOTS_PRODUCT_TOKENS
# `Accept-Encoding: identity`: the body cap is then a cap on the bytes that arrive, and a small
# compressed body cannot expand past it. A server that compresses anyway is recorded, not decoded.
_HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "identity"}
_ROBOTS_HEADERS = {**_HEADERS, "Accept": "text/plain"}
_HTML_HEADERS = {**_HEADERS, "Accept": "text/html"}
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_READ_CHUNK_BYTES = 16 * 1024

ROW_PREFIX = "UCPPROF_ROW "
PLAN_PREFIX = "UCPPROF_PLAN "
SUM_PREFIX = "UCPPROF_SUM "
DONE_LINE = "UCPPROF_DONE"
DISABLED_LINE = f"UCPPROF_DISABLED {FLAG} is off; nothing was read"
REFUSED_PREFIX = "UCPPROF_REFUSED "
STORE_PREFIX = "UCPPROF_STORE "

ROBOTS_OK = "ok"
ROBOTS_ABSENT = "absent"
ROBOTS_DISALLOWED = "disallowed"
ROBOTS_UNAVAILABLE = "unavailable"
CODE_ROBOTS_DISALLOWED = "robots_disallowed"
CODE_ROBOTS_UNAVAILABLE = "robots_unavailable"
CODE_DEADLINE = "deadline"
CODE_OTHER_MARKET = "redirect_other_market"  # --market: the home page redirected to another market's subfolder
CODE_UNRESOLVABLE = "unresolvable"
CODE_NOT_PUBLIC = "not_public"

# The directory's population: the same two tables services/agent_merchant_directory reads. Module
# constants handed straight to `database.fetch_all`, so tests/test_repo_sql_prepare_postgres.py
# plans them. SELECT only.
_DIRECTORY_TIERB_DOMAINS_SQL = """
SELECT DISTINCT shop_domain FROM tierb_cart_link_eligibility
"""

_DIRECTORY_PURCHASABILITY_DOMAINS_SQL = """
SELECT DISTINCT merchant_domain FROM merchant_purchasability
"""

DIRECTORY_READ_TIMEOUT_SECONDS = 30.0

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_STORE_FAILED = 3
STORE_READY_TIMEOUT_SECONDS = 30.0

CAP_CHECKOUT = "dev.ucp.shopping.checkout"
CAP_ORDER = "dev.ucp.shopping.order"
CAP_DISCOUNT = "dev.ucp.shopping.discount"
NETWORK_TOKEN = "network_token"
#: The ACP discovery service that means the merchant takes agent checkouts (ACP 2026-04-17).
ACP_SERVICE_CHECKOUT = "checkout"
#: Statuses that are a clean "this merchant publishes nothing here".
_PUBLISHES_NOTHING = frozenset({404, 410})
# With --woo: the /wp-json/ answer that is "not found here" only when the same host served a UCP
# profile that parses (see `woo_fields`).
_NOT_WP_WITH_UCP = 400
#: A row key that is never printed: the ACP document's SERVICES, without its extensions.
_ACP_SERVICES = "_acp_services"

_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TRANSPORT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_TLD_RE = re.compile(r"^[a-z][a-z0-9-]*$")
# A market subfolder the home page may redirect to: "ca", "en-ca", "fr-ca". Lower case only.
_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_RATE_RE = re.compile(r"^[0-9]{1,6}(?:\.[0-9]{1,12})?$")
_SHOPIFY_SHOP_RE = re.compile(rb"Shopify\.shop\s*=\s*[\"']")
_SHOPIFY_CURRENCY_RE = re.compile(rb"Shopify\.currency\s*=\s*(\{[^{}<]{0,256}\})")
_SHOPIFY_COUNTRY_RE = re.compile(rb"Shopify\.country\s*=\s*[\"']([A-Z]{2})[\"']")
_PAGE_CURRENCY_RES = (
    re.compile(rb'"priceCurrency"\s*:\s*"([A-Z]{3})"'),
    re.compile(rb'og:price:currency["\']\s+content=["\']([A-Z]{3})["\']'),
    re.compile(rb'content=["\']([A-Z]{3})["\']\s+(?:property|name)=["\']og:price:currency["\']'),
)
MARKET_KEYS = ("mkt_home", "mkt_loc", "plat", "cur", "rate", "seen", "page_cur", "woo_cur", "mkt")
MKT_DOMESTIC, MKT_CONVERTED, MKT_OTHER, MKT_UNREAD = "domestic", "converted", "other", "unread"
_MAX_ENTRIES = 256


def is_enabled() -> bool:
    return str(os.getenv(FLAG) or "").strip().lower() in ("1", "true", "on", "yes")


# ── input ────────────────────────────────────────────────────────────────────────────────────


def normalize_domain(raw: Any) -> Optional[str]:
    """A bare public hostname, lower-cased and without a leading `www.`, or None.

    Anything carrying a scheme, a path, a port, userinfo, a query or an IP literal is refused, not
    repaired: a census of the wrong host is worse than no row."""
    if not isinstance(raw, str):
        return None
    d = raw.strip().lower()
    if d.startswith("www."):
        d = d[4:]
    # Equality, not truthiness: the guard's hostname pattern admits no scheme, slash, colon, `@`,
    # query or space, and anything it would have tidied (a trailing dot) is refused here.
    if validate_merchant_domain(d) != d:
        return None
    # `validate_merchant_domain` refuses a dotted-quad; a short numeric form (127.1) is refused
    # here, by its last label, instead of being left for the resolver.
    if not _TLD_RE.fullmatch(d.rsplit(".", 1)[-1]):
        return None
    return d


def split_entries(domains_arg: Optional[str], file_text: Optional[str]) -> List[str]:
    entries: List[str] = []
    for part in (domains_arg or "").split(","):
        if part.strip():
            entries.append(part.strip())
    for line in (file_text or "").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.append(line)
    return entries


def plan_domains(entries: Sequence[str]) -> List[Optional[str]]:
    """Each entry normalized, in order, duplicates dropped. None stands for an entry that was
    refused (it gets a row of its own, without echoing what was typed)."""
    planned: List[Optional[str]] = []
    seen = set()
    for entry in entries:
        d = normalize_domain(entry)
        if d is None:
            planned.append(None)
        elif d not in seen:
            seen.add(d)
            planned.append(d)
    return planned


def well_known_url(domain: str, path: str) -> str:
    """THE ONLY URL BUILDER. A validated bare hostname and one of the path constants."""
    if path not in _PATHS:
        raise ValueError("path is not one of the path constants")
    if not isinstance(domain, str) or validate_merchant_domain(domain) != domain:
        raise ValueError("not a bare public hostname")
    return f"https://{domain}{path}"


def redirect_sibling(host: str, location: str, path: str) -> Optional[str]:
    """The ONE redirect that is followed: apex <-> www of the host just asked, over https, on the
    default port, to the same well-known path. Returns that sibling host, or None to refuse.

    The apex/www pair is always one registrable domain, and needs no public-suffix list to say so
    (a suffix list that misses a registry would call two unrelated shops one domain). This decides
    shape only: the caller rebuilds the URL from the returned host and the path constant, so a
    Location's query, fragment, userinfo and port never reach a request, and it runs both address
    guards on the host before asking it."""
    if not location or not isinstance(location, str):
        return None
    try:
        parsed = urlsplit(location)
        port = parsed.port
    except ValueError:
        return None
    # The path part only: WP_JSON_PATH carries a query, and the Location's query is never used (the
    # next URL is rebuilt from the host and the constant).
    if parsed.scheme != "https" or parsed.path != path.split("?", 1)[0] or port not in (None, 443):
        return None
    target = (parsed.hostname or "").lower().rstrip(".")
    sibling = host[4:] if host.startswith("www.") else f"www.{host}"
    return sibling if target == sibling else None


# ── parsing (never raises) ───────────────────────────────────────────────────────────────────


def _bounded_keys(value: Any) -> List[str]:
    if not isinstance(value, dict):
        return []
    return [k for k in itertools.islice(value, _MAX_ENTRIES) if isinstance(k, str)]


def _bounded_list(value: Any) -> List[Any]:
    return value[:_MAX_ENTRIES] if isinstance(value, list) else []


def _entries_of(value: Any) -> List[Any]:
    """A registry value: the spec's array of entries, or one entry on its own."""
    if isinstance(value, list):
        return _bounded_list(value)
    return [value] if isinstance(value, dict) else []


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else None


def _name(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _NAME_RE.fullmatch(value) else None


def _version(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _VERSION_RE.fullmatch(value) else None


def _load_json(doc: Any) -> Tuple[Any, Optional[str]]:
    if isinstance(doc, (bytes, bytearray, str)):
        if len(doc) > MAX_BODY_BYTES:
            return None, "too_large"
        try:
            return json.loads(doc), None
        except (ValueError, RecursionError):  # ValueError covers JSONDecodeError and bad bytes
            return None, "not_json"
    return doc, None


def _credential_types(instrument: Any) -> List[str]:
    """Credential families an available instrument names for the request: the `type` constants
    under `ucp.request_constraints.properties.credential`, directly or in its anyOf/oneOf."""
    constraints = _get(_get(instrument, "ucp"), "request_constraints")
    found: List[str] = []
    for constraint in _entries_of(constraints):
        credential = _get(_get(constraint, "properties"), "credential")
        branches = [credential] + _bounded_list(_get(credential, "anyOf")) + _bounded_list(_get(credential, "oneOf"))
        for branch in branches:
            type_rule = _get(_get(branch, "properties"), "type")
            for value in [_get(type_rule, "const")] + _bounded_list(_get(type_rule, "enum")):
                if _name(value) and value not in found:
                    found.append(value)
    return found


def _read_ucp_profile(doc: Any) -> Dict[str, Any]:
    doc, problem = _load_json(doc)
    if problem:
        return {"ok": False, "reason": problem}
    if not isinstance(doc, dict):
        return {"ok": False, "reason": "not_an_object"}
    # Both published lines nest the protocol metadata under `ucp`; a flat document is read from
    # the top level.
    ucp = doc["ucp"] if isinstance(doc.get("ucp"), dict) else doc
    raw_version = ucp.get("version")
    if not (isinstance(raw_version, str) and raw_version.strip()):
        raw_version = doc.get("ucp_version")
    if not (isinstance(raw_version, str) and raw_version.strip()):
        return {"ok": False, "reason": "version_missing"}
    version = _version(raw_version.strip())
    if not version:
        return {"ok": False, "reason": "version_invalid"}

    # 2026-08-25 maps each older version to its profile URI; a plain list is read too.
    raw_supported = ucp.get("supported_versions")
    candidates = _bounded_keys(raw_supported) if isinstance(raw_supported, dict) else _bounded_list(raw_supported)
    supported = sorted({v for v in candidates if _version(v) and v != version})

    services: List[Dict[str, Any]] = []

    def push_binding(name: Any, binding: Any) -> None:
        transport = _get(binding, "transport")
        if not isinstance(transport, str) or len(services) >= _MAX_ENTRIES:
            return
        transport = transport.strip().lower()
        if _TRANSPORT_RE.fullmatch(transport):
            services.append({"name": _name(name), "transport": transport})

    raw_services = ucp.get("services")
    if isinstance(raw_services, list):
        for binding in _bounded_list(raw_services):
            push_binding(_get(binding, "name") or _get(binding, "id"), binding)
    else:
        for name in _bounded_keys(raw_services):
            for binding in _entries_of(raw_services[name]):
                push_binding(name, binding)

    capabilities: List[str] = []

    def push_capability(name: Any) -> None:
        if _name(name) and name not in capabilities:
            capabilities.append(name)

    raw_capabilities = ucp.get("capabilities")
    if isinstance(raw_capabilities, list):
        for entry in _bounded_list(raw_capabilities):
            push_capability(entry if isinstance(entry, str) else (_get(entry, "name") or _get(entry, "id")))
    else:
        # A key whose value is null, false or an empty list (no version) is not advertised.
        for name in _bounded_keys(raw_capabilities):
            value = raw_capabilities[name]
            if value is not None and value is not False and value != []:
                push_capability(name)

    # Handlers: id and declared instrument / credential types ONLY. A handler's `config` (merchant
    # account ids, tokenisation endpoints) is never read.
    handlers: Dict[str, List[str]] = {}

    def push_handler(registry_name: Any, entry: Any) -> None:
        if not isinstance(entry, dict):
            return
        key = _name(entry.get("id")) or _name(registry_name)
        if not key or (key not in handlers and len(handlers) >= _MAX_ENTRIES):
            return
        types = handlers.setdefault(key, [])
        for instrument in _bounded_list(entry.get("available_instruments")):
            for value in [_get(instrument, "type")] + _credential_types(instrument):
                if _name(value) and value not in types:
                    types.append(value)

    raw_handlers = ucp.get("payment_handlers")
    if isinstance(raw_handlers, list):
        for entry in _bounded_list(raw_handlers):
            push_handler(_get(entry, "name"), entry)
    else:
        for name in _bounded_keys(raw_handlers):
            for entry in _entries_of(raw_handlers[name]):
                push_handler(name, entry)

    # Signing keys: top-level `keys[]` (2026-08-25), else `signing_keys[]` beside `ucp`
    # (2026-04-08), else inside it. Counted, never printed.
    key_list = next(
        (c for c in (doc.get("keys"), doc.get("signing_keys"), ucp.get("signing_keys")) if isinstance(c, list)), []
    )
    keys = sum(
        1
        for k in _bounded_list(key_list)
        if isinstance(_get(k, "kid"), str) and _get(k, "kid") and isinstance(_get(k, "kty"), str) and _get(k, "kty")
    )

    return {
        "ok": True,
        "ver": version,
        "supported": supported,
        "svc": services,
        "cap": capabilities,
        "ph": handlers,
        "keys": keys,
    }


def parse_ucp_profile(doc: Any) -> Dict[str, Any]:
    """Facts from a `/.well-known/ucp` document (parsed, or its JSON text/bytes).

    NEVER RAISES: anything unreadable is `{"ok": False, "reason": <code>}`."""
    try:
        return _read_ucp_profile(doc)
    except Exception:  # noqa: BLE001 - the contract is that no input can stop the run
        return {"ok": False, "reason": "unreadable"}


def _read_acp_discovery(doc: Any) -> Dict[str, Any]:
    doc, problem = _load_json(doc)
    if problem:
        return {"ok": False, "reason": problem}
    if not isinstance(doc, dict):
        return {"ok": False, "reason": "not_an_object"}
    protocol = doc.get("protocol")
    raw_version = _get(protocol, "version")
    if not (isinstance(raw_version, str) and raw_version.strip()):
        return {"ok": False, "reason": "version_missing"}
    version = _version(raw_version.strip())
    if not version:
        return {"ok": False, "reason": "version_invalid"}
    capabilities = doc.get("capabilities")
    names: List[str] = []
    for value in _bounded_list(_get(capabilities, "services")):
        if _name(value) and value not in names:
            names.append(value)
    services = list(names)
    for extension in _bounded_list(_get(capabilities, "extensions")):
        value = extension if isinstance(extension, str) else _get(extension, "name")
        if _name(value) and value not in names:
            names.append(value)
    return {"ok": True, "ver": version, "cap": names, "services": services}


def parse_acp_discovery(doc: Any) -> Dict[str, Any]:
    """Facts from a `/.well-known/acp.json` document. NEVER RAISES."""
    try:
        return _read_acp_discovery(doc)
    except Exception:  # noqa: BLE001 - as above
        return {"ok": False, "reason": "unreadable"}


# ── fetching ─────────────────────────────────────────────────────────────────────────────────


class Pacer:
    """At most one request per `interval` seconds across the run. Clock and sleep are injected."""

    def __init__(
        self,
        interval: float = MIN_SECONDS_BETWEEN_REQUESTS,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._last: Optional[float] = None

    async def wait(self) -> None:
        if self._last is not None:
            remaining = self._last + self._interval - self._clock()
            if remaining > 0:
                await self._sleep(remaining)
        self._last = self._clock()


def _looks_like_json(content_type: str, body: bytes) -> bool:
    return "json" in content_type.lower() or body.lstrip()[:1] == b"{"


async def _get_capped(
    client: httpx.AsyncClient, url: str, *, text: bool = False, html: bool = False
) -> Tuple[Any, Optional[str], Optional[bytes]]:
    """One GET. Returns (status or error code, Location for a redirect, body for a 200). A 200
    body must look like JSON unless `text` (robots.txt) is asked for. With `html` (the home page,
    `--market` only) the body must be served as HTML and a body over the cap is CUT there and kept:
    the facts read from a home page sit near its top."""
    client.cookies.clear()  # no cookie is ever sent, a redirect hop included
    headers = _ROBOTS_HEADERS if text else _HTML_HEADERS if html else _HEADERS
    async with client.stream("GET", url, headers=headers) as response:
        status = response.status_code
        if status in _REDIRECT_STATUSES:
            return status, response.headers.get("location") or "", None
        if status != 200:
            return status, None, None
        encoding = (response.headers.get("content-encoding") or "").strip().lower()
        if encoding not in ("", "identity"):
            return "encoded_body", None, None
        if html and "html" not in (response.headers.get("content-type") or "").lower():
            return "not_html", None, None
        declared = response.headers.get("content-length") or ""
        if not html and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return "too_large", None, None
        body = bytearray()
        async for chunk in response.aiter_raw(_READ_CHUNK_BYTES):
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                if html:
                    return 200, None, bytes(body[:MAX_BODY_BYTES])  # cut; leaving closes the stream
                return "too_large", None, None  # leaving the block closes the stream unread
        if not text and not html and not _looks_like_json(response.headers.get("content-type") or "", bytes(body)):
            return "not_json", None, None
        return 200, None, bytes(body)


class Fetched(NamedTuple):
    """What one path answered: the HTTP status or a short code, the body (a 200 within the cap
    only), and the host that gave the answer (the sibling, after the one redirect)."""

    code: Any
    body: Optional[bytes]
    host: Optional[str]


class Deadline:
    """The run's own time limit, on the injected clock."""

    def __init__(self, seconds: float, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._at = clock() + seconds

    def passed(self) -> bool:
        return self._clock() >= self._at


def _default_resolver(host: str) -> Any:
    """True when `resolves_only_public` admits the host. Otherwise WHY it did not: the guard answers
    False both for a name that does not resolve and for one that resolves inside, so a refused
    name is looked up once more, only to tell the two apart. The guard alone decides."""
    if resolves_only_public(host) is True:
        return True
    try:
        answers = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return CODE_UNRESOLVABLE
    return False if answers else CODE_UNRESOLVABLE


async def fetch_well_known(
    client: httpx.AsyncClient,
    domain: str,
    path: str,
    *,
    resolver: Callable[[str], Any],
    pacer: Pacer,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    deadline: Optional[Deadline] = None,
) -> Fetched:
    """Ask `path` on `domain`, following the one permitted redirect. The body is present only for a
    200 within the size cap (and, for the two well-known paths, only when it is JSON). Never
    raises. `resolver` answers True for a public host, "unresolvable", or anything else for a
    refusal."""
    host = domain
    for _attempt in ("first", "one-hop"):
        try:
            # THE DEADLINE, before the name is resolved or the pace is waited for.
            if deadline is not None and deadline.passed():
                return Fetched(CODE_DEADLINE, None, None)
            # BOTH guards, before every request, the redirect target included.
            if validate_merchant_domain(host) != host:
                return Fetched("invalid_domain", None, None)
            answer = await asyncio.wait_for(asyncio.to_thread(resolver, host), timeout)
            if answer is not True:
                return Fetched(CODE_UNRESOLVABLE if answer == CODE_UNRESOLVABLE else CODE_NOT_PUBLIC, None, None)
            url = well_known_url(host, path)
            await pacer.wait()
            # ...and again right before the request: the wait above may have crossed it.
            if deadline is not None and deadline.passed():
                return Fetched(CODE_DEADLINE, None, None)
            status, location, body = await asyncio.wait_for(
                _get_capped(client, url, text=path == ROBOTS_PATH), timeout
            )
        except (asyncio.TimeoutError, httpx.TimeoutException):
            return Fetched("timeout", None, None)
        except httpx.HTTPError:
            return Fetched("http_error", None, None)
        except Exception:  # noqa: BLE001 - one domain's failure never stops the run
            return Fetched("fetch_failed", None, None)
        if status not in _REDIRECT_STATUSES:
            return Fetched(status, body, host)
        sibling = redirect_sibling(host, location or "", path)
        if not sibling:
            return Fetched("redirect_refused", None, None)
        host = sibling
    return Fetched("redirect_refused", None, None)  # the one hop was spent on another redirect


# ── --market: the home page ──────────────────────────────────────────────────────────────────


def home_path(locale: Optional[str] = None, slash: bool = False, country: Optional[str] = None) -> str:
    """The home page's path as it is asked AND as robots.txt is asked about it: "/", "/en-ca", "/en-ca/",
    each with "?country=CA" when `country` is given (`--pin-country`). Nothing else (no other query, no
    deeper path) is built."""
    if locale is None:
        path = HOME_PATH
    elif not isinstance(locale, str) or not _LOCALE_RE.fullmatch(locale):
        raise ValueError("not a market subfolder")
    else:
        path = f"/{locale}" + ("/" if slash is True else "")
    if country is None:
        return path
    if not isinstance(country, str) or not _COUNTRY_RE.fullmatch(country):
        raise ValueError("not a two-letter country")
    return f"{path}?country={country}"


def home_url(domain: str, locale: Optional[str] = None, slash: bool = False, country: Optional[str] = None) -> str:
    """THE ONLY HOME-PAGE URL BUILDER: the root of a validated bare hostname, or a market subfolder
    of it that `_LOCALE_RE` admits ("en-ca"), with a trailing slash when `slash` is True ("en-ca/"),
    and "?country=CA" when `country` is given. Nothing else is built (see `home_path`)."""
    if not isinstance(domain, str) or validate_merchant_domain(domain) != domain:
        raise ValueError("not a bare public hostname")
    return f"https://{domain}{home_path(locale, slash, country)}"


def home_redirect(host: str, location: str) -> Optional[Tuple[str, Optional[str], bool]]:
    """The ONE redirect a home page may take: over https on the default port, to the root of the
    apex/www sibling, or to a market subfolder ("/en-ca", "/en-ca/") of this host or its sibling; a
    Location that is only a path ("/en-ca/") is this host's. Returns (host, subfolder or None, whether
    the subfolder had a trailing slash), or None to refuse. As with `redirect_sibling`, only the shape
    is read: the next URL is rebuilt by `home_url`, so no query, fragment, userinfo or port is used."""
    if not location or not isinstance(location, str):
        return None
    try:
        parsed = urlsplit(location)
        port = parsed.port
    except ValueError:
        return None
    if not parsed.scheme and not parsed.netloc and location.startswith("/") and not location.startswith("//"):
        target = host  # a path alone: this host, over the https it was asked on
    elif parsed.scheme != "https" or port not in (None, 443):
        return None
    else:
        target = (parsed.hostname or "").lower().rstrip(".")
    sibling = host[4:] if host.startswith("www.") else f"www.{host}"
    if target not in (host, sibling):
        return None
    path = parsed.path
    if path in ("", HOME_PATH):
        return (sibling, None, False) if target == sibling else None  # the same root again is a loop
    slash = path.endswith("/")
    locale = path[1:-1] if slash else path[1:]
    return (target, locale, slash) if _LOCALE_RE.fullmatch(locale) else None


async def fetch_home(
    client: httpx.AsyncClient,
    domain: str,
    *,
    allowed: Callable[[str, str], Awaitable[Optional[str]]],
    resolver: Callable[[str], Any],
    pacer: Pacer,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    deadline: Optional[Deadline] = None,
    market: Optional[str] = None,
    pin: Optional[str] = None,
) -> Tuple[Fetched, Optional[str]]:
    """The home page, with the one redirect `home_redirect` permits. `allowed(host, path)` is the
    robots.txt rule of that host for that path: None when it allows it, else the code to record; it is
    asked again before the hop is requested (the hop's host may be the sibling, whose robots.txt the
    caller reads then). With `market`, a subfolder whose last part is not that market is not asked
    (`redirect_other_market`). With `pin` ("CA"), every request, the hop included, carries
    "?country=CA" and robots.txt is asked about the path with it. Returns (what was fetched, the
    subfolder followed or None). The same guards as `fetch_well_known`, before every request. Never
    raises."""
    host, locale, slash = domain, None, False
    for _attempt in ("first", "one-hop"):
        try:
            if deadline is not None and deadline.passed():
                return Fetched(CODE_DEADLINE, None, None), locale
            if validate_merchant_domain(host) != host:
                return Fetched("invalid_domain", None, None), locale
            answer = await asyncio.wait_for(asyncio.to_thread(resolver, host), timeout)
            if answer is not True:
                code = CODE_UNRESOLVABLE if answer == CODE_UNRESOLVABLE else CODE_NOT_PUBLIC
                return Fetched(code, None, None), locale
            url = home_url(host, locale, slash, pin)
            await pacer.wait()
            if deadline is not None and deadline.passed():
                return Fetched(CODE_DEADLINE, None, None), locale
            status, location, body = await asyncio.wait_for(_get_capped(client, url, html=True), timeout)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            return Fetched("timeout", None, None), locale
        except httpx.HTTPError:
            return Fetched("http_error", None, None), locale
        except Exception:  # noqa: BLE001 - one domain's failure never stops the run
            return Fetched("fetch_failed", None, None), locale
        if status not in _REDIRECT_STATUSES:
            return Fetched(status, body, host), locale
        if _attempt != "first":
            break  # the one hop is spent: nothing about this second redirect is read, robots.txt included
        hop = home_redirect(host, location or "")
        if hop is None:
            return Fetched("redirect_refused", None, None), locale
        host, locale, slash = hop
        if locale is not None and market is not None and locale.rsplit("-", 1)[-1] != market.lower():
            return Fetched(CODE_OTHER_MARKET, None, None), locale
        refused = await allowed(host, home_path(locale, slash, pin))
        if refused is not None:
            return Fetched(refused, None, None), locale
    return Fetched("redirect_refused", None, None), locale


def _first_currency(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _CURRENCY_RE.fullmatch(value) else None


def parse_home(body: Any) -> Dict[str, Any]:
    """What a home page says about the currency this visitor is charged in. Never raises.

    {"plat": "shopify" or None, "cur", "rate", "seen", "page_cur": [...]}: Shopify's own inline
    `Shopify.currency` ({"active": "CAD", "rate": "1.0"}) and `Shopify.country`, and the distinct
    `priceCurrency` / `og:price:currency` codes on the page (at most MAX_PAGE_CURRENCIES, in order)."""
    facts: Dict[str, Any] = {"plat": None, "cur": None, "rate": None, "seen": None, "page_cur": []}
    try:
        if not isinstance(body, (bytes, bytearray)):
            return facts
        page = bytes(body)
        if _SHOPIFY_SHOP_RE.search(page):
            facts["plat"] = "shopify"
        match = _SHOPIFY_CURRENCY_RE.search(page)
        if match:
            try:
                doc = json.loads(match.group(1).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                doc = None
            if isinstance(doc, dict):
                facts["cur"] = _first_currency(doc.get("active"))
                rate = doc.get("rate")
                rate = rate if isinstance(rate, str) else str(rate) if type(rate) in (int, float) else None
                facts["rate"] = rate if rate is not None and _RATE_RE.fullmatch(rate) else None
        match = _SHOPIFY_COUNTRY_RE.search(page)
        if match:
            facts["seen"] = match.group(1).decode("ascii")
        seen_codes: List[str] = []
        for pattern in _PAGE_CURRENCY_RES:
            for found in pattern.finditer(page):
                code = found.group(1).decode("ascii")
                if code not in seen_codes:
                    seen_codes.append(code)
        facts["page_cur"] = seen_codes[:MAX_PAGE_CURRENCIES]
    except Exception:  # noqa: BLE001 - a parser here never raises
        return {"plat": None, "cur": None, "rate": None, "seen": None, "page_cur": []}
    return facts


def parse_woo_prices(doc: Any) -> Optional[str]:
    """The `currency_code` of the first product the Store API listed, or None. Never raises."""
    try:
        data, reason = _load_json(doc)
        if reason or not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return None
        prices = data[0].get("prices")
        return _first_currency(prices.get("currency_code")) if isinstance(prices, dict) else None
    except Exception:  # noqa: BLE001 - a parser here never raises
        return None


def _rate_value(rate: Optional[str]) -> Optional[float]:
    """Shopify's rate as a positive number, or None when it was not read (missing, not a plain
    number, or 0)."""
    try:
        value = float(rate) if rate is not None else None
    except ValueError:
        return None
    return value if value is not None and value > 0 else None


def market_fields(home: Sequence[Any], locale: Optional[str], woo_prices: Optional[Sequence[Any]],
                  currency: str) -> Dict[str, Any]:
    """The nine keys `--market` adds to a row (see the module doc). `currency` is the market's."""
    code = None if home[0] == CODE_DEADLINE else home[0]
    facts = parse_home(home[1]) if code == 200 else parse_home(None)
    woo_cur = None
    if woo_prices is not None and woo_prices[0] == 200:
        woo_cur = parse_woo_prices(woo_prices[1])
    plat = facts["plat"] or ("woocommerce" if woo_cur else None)
    cur, rate = facts["cur"], facts["rate"]
    if cur is None and woo_cur is not None:
        cur, rate = woo_cur, None
    if cur is None:
        kind = MKT_UNREAD
    elif cur != currency:
        kind = MKT_OTHER
    elif facts["cur"] is None:
        kind = MKT_DOMESTIC  # the Store API's own currency
    elif _rate_value(rate) is None:
        kind = MKT_UNREAD  # Shopify's currency is the market's, but at what rate was not read
    elif _rate_value(rate) == 1.0:
        kind = MKT_DOMESTIC  # Shopify at its own currency
    else:
        kind = MKT_CONVERTED
    return {
        "mkt_home": code, "mkt_loc": locale, "plat": plat, "cur": cur, "rate": rate, "seen": facts["seen"],
        "page_cur": facts["page_cur"], "woo_cur": woo_cur, "mkt": kind,
    }  # fmt: skip


def summarize_market(rows: Iterable[Dict[str, Any]], market: str) -> Dict[str, int]:
    """The totals `--market` adds."""
    totals = {"mkt_domestic": 0, "mkt_converted": 0, "mkt_other": 0, "mkt_unread": 0, "shopify": 0,
              "seen_market": 0, "seen_other": 0}
    for row in rows:
        kind = row.get("mkt")
        totals[f"mkt_{kind}" if kind in (MKT_DOMESTIC, MKT_CONVERTED, MKT_OTHER) else "mkt_unread"] += 1
        totals["shopify"] += 1 if row.get("plat") == "shopify" else 0
        seen = row.get("seen")
        if seen is not None:
            totals["seen_market" if seen == market else "seen_other"] += 1
    return totals


# ── robots.txt (RFC 9309): `services.robots_rules`, shared with crawl_politeness ───────────────

_TooManyRules = robots_rules.TooManyRules
glob_matches = robots_rules.glob_matches
robots_allows = robots_rules.path_allowed


def _robots_rules(text: str) -> robots_rules.Robots:
    """What `text` says to this crawler's names (ROBOTS_TOKENS) and `*`; raises `_TooManyRules`.

    Every group naming one of our names binds and they are merged per name, so a group written for
    an older name still binds and a PivotaAgent Allow does not lift a PivotaBot Disallow -- the
    same reader and rule as `services.crawl_politeness`."""
    return robots_rules.parse(text, ROBOTS_TOKENS, max_rules=MAX_ROBOTS_RULES)


def read_robots(
    domain: str, fetched: Sequence[Any], extra_paths: Sequence[str] = ()
) -> Tuple[str, Dict[str, bool], Optional[str]]:
    """What a fetched robots.txt says about the two well-known paths (and `extra_paths`).

    Returns (state, {path: allowed}, why). `why` is the short code behind an `unavailable`.
    FAIL CLOSED: only a 404/410, an empty file or a file that was read can allow a path. Never
    raises, and nothing here fetches: the text is all it is given. `state` is decided by the two
    well-known paths alone, so asking about `extra_paths` never changes a row's `robots`."""
    nothing = {UCP_PATH: False, ACP_PATH: False, **{p: False for p in extra_paths}}
    everything = {UCP_PATH: True, ACP_PATH: True, **{p: True for p in extra_paths}}
    try:
        status, body = fetched[0], fetched[1]
        if status in (404, 410):
            return ROBOTS_ABSENT, everything, None
        if status != 200 or not isinstance(body, (bytes, bytearray)):
            return ROBOTS_UNAVAILABLE, nothing, str(status)
        try:
            text = bytes(body).decode("utf-8-sig")
        except UnicodeDecodeError:
            return ROBOTS_UNAVAILABLE, nothing, "undecodable"
        if not text.strip():
            return ROBOTS_ABSENT, everything, None
        try:
            robots = _robots_rules(text)
        except _TooManyRules:
            return ROBOTS_UNAVAILABLE, nothing, "too_many_rules"
        allowed = {path: robots_rules.allows(robots, ROBOTS_TOKENS, path) for path in nothing}
        state = ROBOTS_OK if allowed[UCP_PATH] and allowed[ACP_PATH] else ROBOTS_DISALLOWED
        return state, allowed, None
    except Exception:  # noqa: BLE001 - a robots file this cannot read allows nothing
        return ROBOTS_UNAVAILABLE, nothing, "unparseable"


def parse_wp_namespaces(doc: Any) -> Dict[str, Any]:
    """Whether a WordPress REST index lists the WooCommerce Store API (and WooCommerce's own UCP).

    {"ok": True, "woo": bool, "wc_ucp": bool} for a readable `{"namespaces": [...]}` document, else
    {"ok": False, "reason": ...}. Only exact namespace strings count. Never raises."""
    try:
        data, reason = _load_json(doc)
        if reason:
            return {"ok": False, "reason": reason}
        names = data.get("namespaces") if isinstance(data, dict) else None
        if not isinstance(names, list):
            return {"ok": False, "reason": "no_namespaces"}
        names = [n for n in names[:MAX_WP_NAMESPACES] if isinstance(n, str)]
        return {"ok": True, "woo": WOO_STORE_NAMESPACE in names, "wc_ucp": WOO_UCP_NAMESPACE in names}
    except Exception:  # noqa: BLE001 - a parser here never raises
        return {"ok": False, "reason": "unparseable"}


def woo_fields(fetched: Sequence[Any], ucp_profile_read: bool = False) -> Dict[str, Any]:
    """The three keys `--woo` adds to a row: `wp` (the HTTP status, or a short code when none was
    read), `woo` and `wc_ucp` (True / False, or None when the answer does not settle it).

    A 200 that lists namespaces settles both. A 404 or 410 says this is not a WordPress REST index
    at the root (a WordPress with plain permalinks or in a subfolder answers so too, so False is
    "not found here", not "not WooCommerce"). So does a 400 when `ucp_profile_read` (the same host
    served a UCP profile that parses): a hosted platform's answer, not a WordPress index's. Anything
    else settles nothing. Never raises."""
    code = None if fetched[0] == CODE_DEADLINE else fetched[0]
    if code == 200:
        facts = parse_wp_namespaces(fetched[1])
        if facts["ok"]:
            return {"wp": 200, "woo": facts["woo"], "wc_ucp": facts["wc_ucp"]}
        return {"wp": f"wp_{facts['reason']}", "woo": None, "wc_ucp": None}
    if code in _PUBLISHES_NOTHING or (code == _NOT_WP_WITH_UCP and ucp_profile_read is True):
        return {"wp": code, "woo": False, "wc_ucp": False}
    return {"wp": code, "woo": None, "wc_ucp": None}


def summarize_woo(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """The totals `--woo` adds: rows whose `woo` is True, False and None, and rows listing `wc/ucp/v1`."""
    totals = {"woo_yes": 0, "woo_no": 0, "woo_unread": 0, "wc_ucp": 0}
    for row in rows:
        woo = row.get("woo")
        totals["woo_yes" if woo is True else "woo_no" if woo is False else "woo_unread"] += 1
        totals["wc_ucp"] += 1 if row.get("wc_ucp") is True else 0
    return totals


# ── rows ─────────────────────────────────────────────────────────────────────────────────────


def empty_row(domain: Optional[str]) -> Dict[str, Any]:
    return {
        "d": domain, "robots": None, "ucp": None, "ver": None, "supported": [], "svc": [], "cap": [], "ph": {}, "keys": 0,
        "acp": None, "acp_ver": None, "acp_cap": [], "err": None,
    }  # fmt: skip


def build_row(
    domain: str,
    ucp: Sequence[Any],
    acp: Sequence[Any],
    robots: Optional[str] = ROBOTS_ABSENT,
    robots_why: Optional[str] = None,
) -> Dict[str, Any]:
    """One domain's row. A path the deadline kept from being asked stays null, what was read
    before it is kept (it is true), and `err` is then `deadline` whatever else went wrong."""
    row = empty_row(domain)
    row["robots"] = robots
    errors: List[str] = [f"robots_{robots_why}"] if robots == ROBOTS_UNAVAILABLE else []
    out_of_time = CODE_DEADLINE in (ucp[0], acp[0])
    row["ucp"], ucp_body = (None, None) if ucp[0] == CODE_DEADLINE else (ucp[0], ucp[1])
    if isinstance(row["ucp"], str):
        errors.append(f"ucp_{row['ucp']}")
    elif row["ucp"] == 200:
        facts = parse_ucp_profile(ucp_body)
        if facts["ok"]:
            row.update({k: facts[k] for k in ("ver", "supported", "svc", "cap", "ph", "keys")})
        else:
            errors.append(f"ucp_{facts['reason']}")
    row["acp"], acp_body = (None, None) if acp[0] == CODE_DEADLINE else (acp[0], acp[1])
    if isinstance(row["acp"], str):
        errors.append(f"acp_{row['acp']}")
    elif row["acp"] == 200:
        facts = parse_acp_discovery(acp_body)
        if facts["ok"]:
            row["acp_ver"], row["acp_cap"] = facts["ver"], facts["cap"]
            # Not printed (see `printable_row`): the services alone, which the stored fact reads.
            row[_ACP_SERVICES] = facts["services"]
        else:
            errors.append(f"acp_{facts['reason']}")
    row["err"] = CODE_DEADLINE if out_of_time else (errors[0] if errors else None)
    return row


def printable_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """The row as printed: every list cut at MAX_ROW_LIST entries, with `truncated` set when a cut
    was made. The totals are counted on the uncut row."""
    cut = False
    printed = {key: value for key, value in row.items() if not key.startswith("_")}
    for key in ("supported", "svc", "cap", "acp_cap"):
        if len(row[key]) > MAX_ROW_LIST:
            printed[key], cut = row[key][:MAX_ROW_LIST], True
    handlers = dict(itertools.islice(row["ph"].items(), MAX_ROW_LIST))
    cut = cut or len(row["ph"]) > MAX_ROW_LIST or any(len(types) > MAX_ROW_LIST for types in handlers.values())
    printed["ph"] = {name: types[:MAX_ROW_LIST] for name, types in handlers.items()}
    if cut:
        printed["truncated"] = True
    return printed


def summarize(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    totals = {
        "domains": 0, "ucp_ok": 0, "with_checkout": 0, "with_order": 0, "with_discount": 0,
        "handlers_accepting_network_token": 0, "acp_ok": 0, "errors": 0,
        "robots_ok": 0, "robots_absent": 0, "robots_disallowed": 0, "robots_unavailable": 0, "deadline": 0,
    }  # fmt: skip
    for row in rows:
        totals["domains"] += 1
        totals["ucp_ok"] += 1 if row["ucp"] == 200 and row["ver"] else 0
        totals["with_checkout"] += 1 if CAP_CHECKOUT in row["cap"] else 0
        totals["with_order"] += 1 if CAP_ORDER in row["cap"] else 0
        totals["with_discount"] += 1 if CAP_DISCOUNT in row["cap"] else 0
        totals["handlers_accepting_network_token"] += sum(1 for types in row["ph"].values() if NETWORK_TOKEN in types)
        totals["acp_ok"] += 1 if row["acp"] == 200 and row["acp_ver"] else 0
        totals["errors"] += 1 if row["err"] else 0
        totals["deadline"] += 1 if row["err"] == CODE_DEADLINE else 0
        if f"robots_{row['robots']}" in totals:
            totals[f"robots_{row['robots']}"] += 1
    return totals


def _line(prefix: str, payload: Dict[str, Any]) -> str:
    return prefix + json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


# ── the run ──────────────────────────────────────────────────────────────────────────────────


def _plain(number: float) -> Any:
    return int(number) if float(number).is_integer() else number


# ── the stored fact (only with --store) ──────────────────────────────────────────────────────


def _path_offers_checkout(status: Any, readable: bool, offers: bool) -> Optional[bool]:
    """True / False for a path that answered cleanly, None for one that could not be read."""
    if readable:
        return offers
    if type(status) is int and status in _PUBLISHES_NOTHING:
        return False
    return None


def checkout_check(row: Dict[str, Any]) -> Any:
    """One UNCUT row as the `Check` the fact store takes (db.merchant_agent_checkout_facts).

    A document is readable when it answered 200 and gave a valid version, the same test the
    totals use for `ucp_ok` / `acp_ok`. Pure: no I/O."""
    from db import merchant_agent_checkout_facts as facts  # noqa: PLC0415 - only a storing run needs it

    ucp = _path_offers_checkout(row["ucp"], row["ucp"] == 200 and bool(row["ver"]), CAP_CHECKOUT in row["cap"])
    acp = _path_offers_checkout(
        row["acp"], row["acp"] == 200 and bool(row["acp_ver"]), ACP_SERVICE_CHECKOUT in row.get(_ACP_SERVICES, ()))
    # The version of a readable profile, whether or not it lists checkout. A 404 has none.
    version = row["ver"] if ucp is not None and row["ucp"] == 200 else None
    if ucp is True or acp is True:
        return facts.Check(facts.PUBLISHES, "ok", ucp, acp, version)
    if ucp is False and acp is False:
        return facts.Check(facts.DOES_NOT_PUBLISH, "ok", False, False, version)
    code = row["err"] or (f"ucp_{row['ucp']}" if ucp is None else f"acp_{row['acp']}")
    return facts.Check(facts.UNREADABLE, str(code).lower(), ucp, acp, version)


class RowStore:
    """Hands each row's check to `write(domain, check) -> bool` and counts what happened.

    A write that raises or answers anything but True is a failure, and the run goes on."""

    def __init__(self, write: Callable[[str, Any], Awaitable[bool]]) -> None:
        self._write = write
        self.counts: Dict[str, int] = {
            "written": 0, "failed": 0, "skipped": 0, "publishes": 0, "does_not_publish": 0, "unreadable": 0,
        }  # fmt: skip

    async def take(self, row: Dict[str, Any]) -> None:
        if not row["d"]:
            self.counts["skipped"] += 1
            return
        try:
            check = checkout_check(row)
            written = await self._write(row["d"], check) is True
        except Exception:  # noqa: BLE001 - one domain's write never stops the run
            written = False
        if written:
            self.counts["written"] += 1
            self.counts[check.outcome] += 1
        else:
            self.counts["failed"] += 1


async def run(
    planned: Sequence[Optional[str]],
    *,
    out: Callable[[str], None],
    transport: Optional[httpx.AsyncBaseTransport] = None,
    resolver: Optional[Callable[[str], Any]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    store: Optional[RowStore] = None,
    woo: bool = False,
    market: Optional[str] = None,
    currency: Optional[str] = None,
    pin_country: bool = False,
) -> Dict[str, int]:
    """Census the planned domains (see `plan_domains`) and print the plan, the rows, the totals and
    the done line through `out`. `transport`, `resolver`, `clock` and `sleep` are test seams; left
    alone, the resolver is `resolves_only_public` (through `_default_resolver`) and the transport
    is httpx's own."""
    resolve = resolver or _default_resolver
    pacer = Pacer(clock=clock, sleep=sleep)
    rows: List[Dict[str, Any]] = []
    if (market is None) != (currency is None):
        raise ValueError("a market and its currency go together")
    if pin_country and market is None:
        raise ValueError("a pinned country needs a market")
    pin = market if pin_country else None
    asked_home = home_path(None, False, pin)  # "/" or "/?country=CA": robots.txt is asked about this
    per_domain = (MAX_REQUESTS_PER_DOMAIN + (MAX_WOO_REQUESTS_PER_DOMAIN if woo else 0)
                  + (MAX_MARKET_REQUESTS_PER_DOMAIN if market else 0))
    plan: Dict[str, Any] = {
        "domains": len(planned),
        "max_requests": per_domain * sum(1 for d in planned if d is not None),
        "pace_seconds": _plain(MIN_SECONDS_BETWEEN_REQUESTS),
        "deadline_seconds": _plain(deadline_seconds),
    }
    if market:
        plan.update(market=market, currency=currency)
    if pin:
        plan.update(pin=pin)
    out(_line(PLAN_PREFIX, plan))
    deadline = Deadline(deadline_seconds, clock)
    # trust_env=False: no proxy and no .netrc credential from the environment reaches a request.
    async with httpx.AsyncClient(
        transport=transport, timeout=timeout, follow_redirects=False, trust_env=False
    ) as client:
        for domain in planned:
            try:
                if domain is None:
                    row = empty_row(None)
                    row["err"] = "invalid_domain"
                else:
                    ask = {"resolver": resolve, "pacer": pacer, "timeout": timeout, "deadline": deadline}
                    # ROBOTS FIRST. A path it does not allow is never requested.
                    robots = await fetch_well_known(client, domain, ROBOTS_PATH, **ask)
                    if robots.code == CODE_DEADLINE:
                        row = build_row(domain, robots, robots, None)
                        if woo:
                            row.update(woo_fields(robots))
                        if market:
                            row.update(market_fields(robots, None, None, currency))
                    else:
                        extra = ((WP_JSON_PATH,) if woo else ()) + ((asked_home,) if market else ()) + (
                            (WOO_PRICES_PATH,) if market and woo else ())
                        state, allowed, why = read_robots(domain, robots, extra)
                        refusal = CODE_ROBOTS_UNAVAILABLE if state == ROBOTS_UNAVAILABLE else CODE_ROBOTS_DISALLOWED
                        # The host that answered robots.txt (the sibling, after the one redirect) is
                        # where the two paths are asked. It is guarded again inside each fetch.
                        host = robots.host or domain
                        fetched: Dict[str, Sequence[Any]] = {}
                        for path in (UCP_PATH, ACP_PATH):
                            if allowed[path] is True:
                                fetched[path] = await fetch_well_known(client, host, path, **ask)
                            else:
                                fetched[path] = (refusal, None)
                        row = build_row(domain, fetched[UCP_PATH], fetched[ACP_PATH], state, why)
                        if woo:
                            # After the two well-known paths, on the same host, under the same robots
                            # rule; never part of `err` or of the stored fact.
                            if allowed[WP_JSON_PATH] is True:
                                wp = await fetch_well_known(client, host, WP_JSON_PATH, **ask)
                            else:
                                wp = (refusal, None)
                            ucp = fetched[UCP_PATH]
                            ucp_read = ucp[0] == 200 and parse_ucp_profile(ucp[1])["ok"] is True
                            row.update(woo_fields(wp, ucp_profile_read=ucp_read))
                        if market:
                            # Last, on the same host, under the same robots rule (asked again for the
                            # hop's path; the sibling's own robots.txt is read first when this row did
                            # not read it); never part of `err` or of the stored fact.
                            read: Dict[str, Fetched] = {domain: robots}
                            if robots.host:
                                read[robots.host] = robots

                            # fetch_home asks this at most once (for its one hop), so a host not in
                            # `read` is fetched at most once per row.
                            async def allows(on: str, path: str, _read: Dict[str, Fetched] = read) -> Optional[str]:
                                fetched_robots = _read.get(on)
                                if fetched_robots is None:
                                    fetched_robots = await fetch_well_known(client, on, ROBOTS_PATH, **ask)
                                    if fetched_robots.code == CODE_DEADLINE:
                                        return CODE_DEADLINE
                                on_state, on_allowed, _ = read_robots(on, fetched_robots, (path,))
                                if on_allowed.get(path) is True:
                                    return None
                                return CODE_ROBOTS_UNAVAILABLE if on_state == ROBOTS_UNAVAILABLE else CODE_ROBOTS_DISALLOWED

                            if allowed[asked_home] is True:
                                home, locale = await fetch_home(client, host, allowed=allows, market=market,
                                                                pin=pin, **ask)
                            else:
                                home, locale = (refusal, None), None
                            prices: Optional[Sequence[Any]] = None
                            if woo and row.get("woo") is True:
                                prices = (await fetch_well_known(client, host, WOO_PRICES_PATH, **ask)
                                          if allowed[WOO_PRICES_PATH] is True else (refusal, None))
                            row.update(market_fields(home, locale, prices, currency))
            except Exception:  # noqa: BLE001 - a per-domain failure never stops the run
                row = empty_row(domain)
                row["err"] = "row_failed"
            if woo:
                for key, value in (("wp", None), ("woo", None), ("wc_ucp", None)):
                    row.setdefault(key, value)
            if market:
                for key in MARKET_KEYS:
                    row.setdefault(key, [] if key == "page_cur" else MKT_UNREAD if key == "mkt" else None)
            rows.append(row)
            out(_line(ROW_PREFIX, printable_row(row)))
            if store is not None:
                # The UNCUT row: the printed one may have lost the capability that decides the fact.
                await store.take(row)
    totals = summarize(rows)
    if woo:
        totals.update(summarize_woo(rows))
    if market:
        totals.update(summarize_market(rows, market))
    out(_line(SUM_PREFIX, totals))
    if store is not None:
        out(_line(STORE_PREFIX, store.counts))
    out(DONE_LINE)
    return totals


def _print(line: str) -> None:
    print(line, flush=True)


async def read_directory_domains() -> List[str]:
    """The directory's distinct domains: two SELECTs on the process database, nothing written.

    Connects only if nothing has (a test's own connection is left alone) and disconnects what it
    connected. Each read is bounded here; the pool's own `statement_timeout`
    (DB_STATEMENT_TIMEOUT_SECONDS) applies as well when the job sets it."""
    from db.database import database  # noqa: PLC0415 - only this population needs the database
    from utils.database_readiness import connect_database_with_timeout  # noqa: PLC0415

    connected_here = not database.is_connected
    if connected_here:
        await connect_database_with_timeout(DIRECTORY_READ_TIMEOUT_SECONDS, db=database)
    try:
        tierb = await asyncio.wait_for(
            database.fetch_all(_DIRECTORY_TIERB_DOMAINS_SQL), DIRECTORY_READ_TIMEOUT_SECONDS
        )
        purchasability = await asyncio.wait_for(
            database.fetch_all(_DIRECTORY_PURCHASABILITY_DOMAINS_SQL), DIRECTORY_READ_TIMEOUT_SECONDS
        )
    finally:
        if connected_here:
            await database.disconnect()
    values = [dict(row).get("shop_domain") for row in tierb]
    values += [dict(row).get("merchant_domain") for row in purchasability]
    return [v for v in values if isinstance(v, str) and v.strip()]


def plan_directory(values: Sequence[str]) -> List[Optional[str]]:
    """Directory values normalized, de-duplicated and sorted. A stored value that is not a bare
    public hostname keeps a row of its own (None), after the sorted domains."""
    planned = plan_domains(values)
    domains = sorted(d for d in planned if d is not None)
    return domains + [None] * (len(planned) - len(domains))


async def amain(args: Any, *, out: Callable[[str], None], **seams: Any) -> int:
    if args.from_directory:
        if args.domains.strip() or args.domains_file:
            out(f"{REFUSED_PREFIX}conflicting_sources --from-directory cannot be combined with --domains or --domains-file")
            return EXIT_REFUSED
        try:
            planned = plan_directory(await read_directory_domains())
        except Exception as exc:  # noqa: BLE001 - mapped to a line and an exit code, never a traceback
            out(f"{REFUSED_PREFIX}directory_unreadable error_type={type(exc).__name__}")
            return EXIT_REFUSED
    else:
        file_text: Optional[str] = None
        if args.domains_file:
            try:
                with open(args.domains_file, "rb") as handle:
                    raw = handle.read(MAX_DOMAINS_FILE_BYTES + 1)
                if len(raw) > MAX_DOMAINS_FILE_BYTES:
                    raise ValueError("domains file too large")
                file_text = raw.decode("utf-8")
            except (OSError, ValueError):
                out(f"{REFUSED_PREFIX}domains_file_unreadable")
                return EXIT_REFUSED
        planned = plan_domains(split_entries(args.domains, file_text))
    if not planned:
        out(f"{REFUSED_PREFIX}no_domains")
        return EXIT_REFUSED
    if len(planned) > MAX_DOMAINS:
        out(f"{REFUSED_PREFIX}too_many_domains n={len(planned)} max={MAX_DOMAINS}; nothing was read")
        return EXIT_REFUSED
    if not 0 < args.deadline_seconds <= 86400:
        out(f"{REFUSED_PREFIX}bad_deadline --deadline-seconds must be above 0 and at most 86400")
        return EXIT_REFUSED
    market_args: Dict[str, Any] = {}
    if getattr(args, "pin_country", False) and not getattr(args, "market", ""):
        out(f"{REFUSED_PREFIX}pin_without_market --pin-country is taken only with --market; nothing was read")
        return EXIT_REFUSED
    if getattr(args, "market", "") and getattr(args, "store", False):
        out(f"{REFUSED_PREFIX}market_with_store --market is a measure and is not taken with --store; nothing was read")
        return EXIT_REFUSED
    if getattr(args, "market", ""):
        from services import market_registry  # noqa: PLC0415 - only a --market run needs the registry

        entry = market_registry.market_or_none(args.market)
        code = market_registry.normalize_market(args.market)
        if entry is None or not _CURRENCY_RE.fullmatch(str(entry.get("currency") or "")):
            out(f"{REFUSED_PREFIX}bad_market {market_registry.market_echo(args.market)} is not a registry market; nothing was read")
            return EXIT_REFUSED
        market_args = {"market": code, "currency": entry["currency"]}
        if getattr(args, "pin_country", False):
            market_args["pin_country"] = True
    if not getattr(args, "store", False):
        await run(planned, out=out, deadline_seconds=args.deadline_seconds, woo=bool(getattr(args, "woo", False)),
                  **market_args, **seams)
        return EXIT_OK
    return await _run_storing(planned, args, out=out, **market_args, **seams)


async def _run_storing(planned: Sequence[Optional[str]], args: Any, *, out: Callable[[str], None],
                       market: Optional[str] = None, currency: Optional[str] = None,
                       pin_country: bool = False, **seams: Any) -> int:
    """The same run, with each row's check stored. Refuses BEFORE the first request when the fact
    table cannot be read; connects only if nothing has and disconnects what it connected."""
    from db import merchant_agent_checkout_facts as facts  # noqa: PLC0415 - only a storing run needs it
    from db.database import database  # noqa: PLC0415
    from utils.database_readiness import connect_database_with_timeout  # noqa: PLC0415

    connected_here = not database.is_connected
    try:
        if connected_here:
            await connect_database_with_timeout(STORE_READY_TIMEOUT_SECONDS, db=database)
        ready = await facts.table_is_readable()
    except Exception as exc:  # noqa: BLE001 - mapped to a line and an exit code, never a traceback
        out(f"{REFUSED_PREFIX}store_unavailable error_type={type(exc).__name__}; nothing was read")
        return EXIT_REFUSED
    try:
        if not ready:
            out(f"{REFUSED_PREFIX}store_unavailable table={facts.TABLE}; nothing was read")
            return EXIT_REFUSED
        store = RowStore(facts.record_check)
        await run(planned, out=out, deadline_seconds=args.deadline_seconds, store=store,
                  woo=bool(getattr(args, "woo", False)), market=market, currency=currency,
                  pin_country=pin_country, **seams)
        return EXIT_STORE_FAILED if store.counts["failed"] else EXIT_OK
    finally:
        if connected_here and database.is_connected:
            await database.disconnect()


def main(argv: Optional[List[str]] = None, *, out: Callable[[str], None] = _print, **seams: Any) -> int:
    # THE DIAL COMES FIRST: off means no argument parsing, no file, no database, no name lookup,
    # no socket.
    if not is_enabled():
        out(DISABLED_LINE)
        return EXIT_OK

    import argparse  # noqa: PLC0415 - only the CLI needs it

    parser = argparse.ArgumentParser(
        prog="python -m jobs.merchant_protocol_profile_census",
        description="Read each domain's robots.txt, /.well-known/ucp and /.well-known/acp.json once and print "
        f"what it publishes. Read-only unless --store. At most {MAX_DOMAINS} domains per run.",
    )
    parser.add_argument("--domains", default="", help="comma-separated bare hostnames")
    parser.add_argument("--domains-file", default="", help="a file with one bare hostname per line")
    parser.add_argument("--from-directory", action="store_true",
                        help="the merchant directory's domains, read from the database (not with --domains*)")
    parser.add_argument("--deadline-seconds", type=float, default=DEFAULT_DEADLINE_SECONDS,
                        help="stop sending requests this long after the crawl starts (default %(default)s)")
    parser.add_argument("--store", action="store_true",
                        help="also store each domain's check in merchant_agent_checkout_facts (migration 294)")
    parser.add_argument("--woo", action="store_true",
                        help="also ask /wp-json/?_fields=namespaces and print whether the store runs WooCommerce")
    parser.add_argument("--market", default="",
                        help="a registry market (CA): also read the home page and print the currency this visitor "
                        "is charged in, against that market's currency (not with --store)")
    parser.add_argument("--pin-country", action="store_true",
                        help="with --market: ask the home page as /?country=<market>, so Shopify answers for that "
                        "market and not for where this job's address is placed")
    args = parser.parse_args(argv)

    # httpx logs every request URL at INFO; this job's own lines are the whole output. The levels are
    # put back afterwards: a caller in the same process (a test run, another job) keeps its own.
    quieted = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    for name in quieted:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        return asyncio.run(amain(args, out=out, **seams))
    finally:
        for name, level in quieted.items():
            logging.getLogger(name).setLevel(level)


if __name__ == "__main__":
    sys.exit(main())
