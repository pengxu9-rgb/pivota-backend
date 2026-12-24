"""One-off: how many stores publish a customer service contact a buyer could use after an order? Read-only.

An order placed at a store gives us an order number, the store's order page and a total; no protocol answer
carries the store's support address. Stores publish one on their own pages. This job measures how often, and
on which page, before anything is built on it. It STORES NOTHING and it never prints an address: a row says
that one was found, on which page, and what kind it is.

For each store, one request at a time:

    GET https://{store}/robots.txt                      first; a page it does not allow is never asked
    GET https://{store}/policies/contact-information    Shopify's contact policy page
    GET https://{store}/policies/refund-policy          unless the first answer says this is not a Shopify store

and only while no usable address has been found, the usual contact pages:

    Shopify     /pages/contact, /pages/contact-us
    otherwise   /contact, /contact-us, /pages/contact

Never more than those six pages, each at most once. No other path is asked, but for where the store itself moved one of
them (below). No form is sent, no cookie is kept, no search, cart, checkout or account page is read.

DARK, AND ONLY FROM THE CRAWL JOB. Nothing is read unless all of these hold; each refusal is one line, exit 2:

    STORE_SUPPORT_CONTACT_CHECK_ENABLED on      else SUPCON_DISABLED, exit 0
    CLOUD_RUN_JOB set                           store pages are read from the crawl network, never a laptop. This
                                                proves a cloud job, not the subnet: the runbook pins the subnet
    CRAWL_SHOPIFY_EDGE_PACER_ENABLED on         every request here takes a slot of the budget all crawl jobs share
    CRAWL_ROBOTS_ENABLED not off                robots.txt decides
    the database answers                        it holds that shared budget (and the directory)

REQUEST RULES. https on the default port only; both address guards (`validate_merchant_domain`,
`resolves_only_public`) before every request, robots.txt redirects included; `services.crawl_politeness` for
robots.txt, the store's own interval, Crawl-delay and backoff; request starts at least 1.5 s apart over the whole
run; a page is read up to 2 MB and cut there; no retry. A page's redirect is followed (at most twice) only to
the SAME page: the apex/www sibling, a trailing slash, or a market subfolder ("/en-ca/pages/contact"). One that
goes to another page of the list above has that page asked instead (`other_page`).

A STORE THAT MOVED IS FOLLOWED ONLY WHERE IT STAYS ITSELF, as part of the same two hops:
  * to another domain WITH THE SAME NAME (shop.us to shop.com), or its shop. or www. host, when it sends us to the same
    page or to the front there;
  * to where a contact page went, on the store's own domain, a subdomain of it or a domain of the same name, when the
    address itself says contact, help or support (/pages/help, help.shop.com). At most two such pages a store, never
    with the redirect's query, and never an account, order, cart, checkout or search page.
Every page starts at the store's own address, so a page is read elsewhere only where the store itself sends that page.
Whether a host is the store's is always judged against the store, never against the hop before. Each new host's robots.txt
is read first, and every rule here applies there too. After three refusals by help sites none is asked again in this run:
a refusal there counts towards the end of the run like any other. Anything else is recorded (`home`,
`moved`, `locked`, `other_domain`), never followed. A moved page that gives nothing is recorded as `moved`, and one that
could not be read, or was only looked for at the front of a new domain, as `moved_unread`. The next URL is always rebuilt by `page_url`. A robots.txt redirect is followed only to another /robots.txt.

ANY REFUSAL ENDS THE STORE. A 401, 403, 429, 5xx, a bot challenge, a locked store, a timeout or a robots.txt that
could not be read means no further request to that store in this run. robots.txt fails CLOSED here: only a
complete 200, a 404 or a 410 counts as read. Five stores throttling us, or eight answering with a bot challenge,
within two minutes ends the run: the address is shared.

WHAT COUNTS AS A USABLE ADDRESS. An email in a mailto link, in the page's visible text or in its JSON-LD, whose
domain is the store's own (`own`), the same brand name elsewhere (`brand`: shop.co.uk for shop.com), a help-desk
service (`helpdesk`) or a free mailbox (`free`). Any other domain is `unsure`: it may be a parent company or a
web agency, and a person has to look. privacy@, press@, careers@, wholesale@, no-reply@ and the like are not
customer service and are never chosen, nor is a placeholder (you@example.com). `role` says how sure the mailbox
name is: `support`, `general` (info@), or `other` (a name we do not know: a person, or a department).
AN ADDRESS THE STORE HIDES FROM BOTS IS LEFT HIDDEN. Cloudflare's email protection, "help [at] shop" and an
address cut up by tags are counted (`hidden_email`), never put together.

OUTPUT (stdout):

    SUPCON_PLAN {"domains":n,"max_requests":n,"pace_seconds":1.5,"budget_seconds":n}
    SUPCON_ROW  {"d":..,"out":..,"shopify":bool,"pages":{page: status or code},
                 "email":{"page":..,"dom":own|brand|helpdesk|free|unsure,"role":support|general|other,
                          "how":mailto|jsonld|text}|null,
                 "agree":bool|null,"returns_page":bool|null,"phone":bool,"form":bool,"hidden":bool,"followed":bool,"err":..|null}
    SUPCON_SUM  {..}
    SUPCON_DONE

`out` is the first of these that holds:

    email          a usable address
    email_unsure   only an address on an unrelated domain
    unread         the store refused us or did not answer, so nothing can be said about it (`err` says why)
    hidden_email   an address people can see and bots are asked not to
    form           no address, but a contact form (a text box on a contact page, or Shopify's contact form)
    phone          only a telephone link
    moved          a contact page lives somewhere else (a help centre) that was not followed or gave nothing
    nothing        pages were read and none of the above was on them
    closed         robots.txt closes a policy or contact page, and no other page exists
    no_page        none of the pages exists
    not_asked      the run ended first (budget, or the shared address was refused)
    invalid        not a bare public hostname

A page robots.txt closes does not make a store `unread`: we may never read that page, so an address there is one
we cannot have, and the store stays in the count.

`followed` is true when a page was read where the store had moved it. No row says where that was.
`agree` compares the two policy pages when both carry a usable address: true when they have one in common.
`returns_page` says whether the refund policy page exists (null: not asked, or not read).
The totals carry `asked` (domains less not_asked and invalid) and `answered` (asked less unread). What is certain:
at least email/asked of the stores publish a usable address, and at most (email + unread)/asked could. email/answered
is an estimate that leans high: a store without an address is asked more pages, so it has more chances to refuse.

EXIT 0 every store was asked; 2 refused, nothing read; 3 the run ended early and the totals are partial.

KNOWN LIMITS. A contact form or address drawn by a script (a chat widget) is not seen, so `nothing` means "not in
the page as served". Free text phone numbers are not read. A soft 404, or a bot wall served as an ordinary page
(status 200, no Cloudflare header), counts as a page. A page longer than 2 MB is cut, which can lose a footer.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Protocol, Sequence, Set, Tuple
from urllib.parse import unquote, urlsplit

import httpx

from jobs.crawl_job_common import MIN_REQUEST_INTERVAL_S, BudgetExhausted, PacedTransport, RequestPacer
from jobs.merchant_protocol_profile_census import MAX_DOMAINS_FILE_BYTES, plan_directory, plan_domains, split_entries
from services import crawl_identity, crawl_ip_throttle, crawl_politeness, shopify_edge_pacer
from services.agent_card_issuance import resolves_only_public, validate_merchant_domain

FLAG = "STORE_SUPPORT_CONTACT_CHECK_ENABLED"
CLOUD_JOB_ENV = "CLOUD_RUN_JOB"

POLICY_CONTACT, POLICY_REFUND = "policy_contact", "policy_refund"
PAGES: Dict[str, str] = {
    POLICY_CONTACT: "/policies/contact-information",
    POLICY_REFUND: "/policies/refund-policy",
    "pages_contact": "/pages/contact",
    "pages_contact_us": "/pages/contact-us",
    "contact": "/contact",
    "contact_us": "/contact-us",
}
SHOPIFY_CONTACT_PAGES = ("pages_contact", "pages_contact_us")
OTHER_CONTACT_PAGES = ("contact", "contact_us", "pages_contact")
CONTACT_PAGES = frozenset(SHOPIFY_CONTACT_PAGES + OTHER_CONTACT_PAGES)

MAX_DOMAINS = 300
MAX_PAGES_PER_STORE = len(PAGES)  # no page is asked twice
MAX_REDIRECTS = 2
MAX_ROBOTS_REQUESTS = 1 + 3  # crawl_politeness follows at most three robots.txt redirects
MAX_HOSTS_PER_STORE = 5  # the store, the domain it moved to, the www/apex sibling of each, and one for its help pages
MAX_MOVED_PAGES_PER_STORE = 2
MAX_HELP_REFUSALS = 3  # in one run; below what ends it (THROTTLED_HOSTS_STOP)
#: Each page and its hops, plus robots.txt of every host.
MAX_REQUESTS_PER_STORE = MAX_PAGES_PER_STORE * (1 + MAX_REDIRECTS) + MAX_HOSTS_PER_STORE * MAX_ROBOTS_REQUESTS
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_ROBOTS_BYTES = 512 * 1024  # a longer one is not read in part: the rest could forbid what the start allows
MAX_EMAILS_PER_PAGE = 50
MAX_JSONLD_CHARS = 256 * 1024
MAX_JSONLD_NODES = 5000
REQUEST_TIMEOUT_S = 10.0  # each network step
#: A whole request, or a whole robots.txt read. Longer than any healthy one: it includes the wait for a slot of the
#: budget the crawl jobs share, which must not read as a store that did not answer.
TOTAL_TIMEOUT_S = 45.0
POLITE_MAX_WAIT_S = 15.0
DEFAULT_BUDGET_S = 2200.0  # fits between two hourly purchasability sweeps (see the runbook)
MAX_BUDGET_S = 6 * 3600.0
THROTTLED_HOSTS_STOP = 5
CHALLENGED_HOSTS_STOP = 8
REFUSED_WINDOW_S = 120.0
DB_CONNECT_TIMEOUT_S = 30.0
_READ_CHUNK_BYTES = 16 * 1024

PLAN_PREFIX, ROW_PREFIX, SUM_PREFIX = "SUPCON_PLAN ", "SUPCON_ROW ", "SUPCON_SUM "
REFUSED_PREFIX = "SUPCON_REFUSED "
DONE_LINE = "SUPCON_DONE"
DISABLED_LINE = f"SUPCON_DISABLED {FLAG} is off; nothing was read"
EXIT_OK, EXIT_REFUSED, EXIT_PARTIAL = 0, 2, 3

OUTCOMES = ("email", "email_unsure", "unread", "hidden_email", "form", "phone", "moved", "nothing", "closed", "no_page",
            "not_asked", "invalid")
#: Outcomes that say nothing about what the store publishes.
_NOT_ANSWERED = ("unread", "not_asked", "invalid")

# Codes a page can answer with, besides an HTTP status.
CODE_HOME, CODE_MOVED, CODE_OTHER_PAGE = "home", "moved", "other_page"
CODE_ROBOTS_DISALLOWED, CODE_ROBOTS_UNREAD = "robots_disallowed", "robots_unread"
CODE_BUDGET, CODE_IP_THROTTLED = "budget", "ip_throttled"
CODE_LOCKED = "locked"  # Shopify's password page: the store is not open to anyone
CODE_OTHER_DOMAIN = "other_domain"  # the store itself lives on another domain now
CODE_LOOP = "redirect_loop"
CODE_MOVED_UNREAD = "moved_unread"  # a page was sought where the store moved it, and that could not be read
CODE_NOT_SAVED = "not_saved"  # only of a run that saves: its writes kept failing
#: The page does not exist here, so its absence is a fact about the store.
_NO_PAGE = frozenset({404, 410, CODE_HOME})
#: The next page may be asked. EVERY OTHER CODE ENDS THE STORE, so a new code is a stop until someone decides
#: otherwise.
_GO_ON = _NO_PAGE | {200, CODE_MOVED, CODE_MOVED_UNREAD, CODE_OTHER_PAGE, CODE_ROBOTS_DISALLOWED, CODE_LOOP, "not_html"}

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_HEADERS = {"User-Agent": crawl_identity.DECLARED_USER_AGENT, "Accept": "text/html", "Accept-Encoding": "identity"}
_LOCALE_RE = re.compile(r"[a-z]{2}(?:-[a-z]{2})?", re.IGNORECASE)
_MOVED_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_-]{1,64}){1,5}(?:\.html?)?/?")
#: Words of an address, or two neighbouring ones read as one ("customer-service", "sign-in").
_HELP_WORDS = frozenset({"contact", "contacts", "contactus", "support", "help", "helpdesk", "helpcenter", "helpcentre", "faq", "faqs",
                         "customercare", "customerservice", "customerservices", "customersupport", "kontakt", "contacto"})
_NEVER_ASKED = frozenset({"account", "accounts", "myaccount", "login", "logout", "logoff", "signin", "signup", "signout", "register",
                          "authentication", "auth", "password", "cart", "basket", "bag", "wishlist", "checkout", "checkouts", "order",
                          "orders", "orderstatus", "search", "challenge", "admin", "api", "cdn", "unsubscribe", "access",
                          "unauthenticated", "oauth", "oauth2", "sso", "saml", "session", "sessions", "profile", "member", "members"})
_NEVER_ASKED_HOSTS = _NEVER_ASKED | {"id", "my"}


# ── reading a page (pure, linear, never raises on any text) ─────────────────────────────────────────────────

_TAG_RE = re.compile(r"<(?:(!--)|(/?)([a-zA-Z][a-zA-Z0-9:-]{0,40}))")
#: The end of a tag, or a quoted value inside it (which may hold a ">").
_TAG_END_RE = re.compile(r"""=\s{0,8}(["'])|>""")
_ATTR_RE = re.compile(r"""([a-zA-Z_:@][a-zA-Z0-9_:@.-]{0,60})\s{0,8}=\s{0,8}(?:"([^"]*)"|'([^']*)'|([^\s"'<>]+))""")
#: Stands for a tag in the text a visitor reads: two texts with one between them are two texts.
_TAG_MARK = "\x1f"
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
#: Elements whose content is not text a visitor reads.
_SKIPPED = {name: re.compile(rf"</{name}\b", re.IGNORECASE) for name in ("script", "style", "noscript", "template")}
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+'@-])([A-Za-z0-9][A-Za-z0-9._%+'-]{0,63})@((?:[A-Za-z0-9-]{1,63}\.){1,4}[A-Za-z]{2,24})(?![A-Za-z0-9@-])")
#: An address cut up by tags ("help<i>@</i>shop.com"): people read it, and what sits between the tags may be a decoy.
_CUT_RE = re.compile(rf"[A-Za-z0-9](?:{_TAG_MARK}{{1,8}}@{_TAG_MARK}{{0,8}}|@{_TAG_MARK}{{1,8}})"
                     r"(?:[A-Za-z0-9-]{1,63}\.){1,4}[A-Za-z]{2,24}")
_AT_RE = re.compile(r"(?<![A-Za-z0-9._-])[A-Za-z0-9._-]{1,64}\s{0,3}[\[({]\s{0,3}at\s{0,3}[\])}]\s{0,3}[A-Za-z0-9-]{1,63}", re.IGNORECASE)


class Email(NamedTuple):
    address: str  # lower-cased; never printed
    how: str      # mailto | jsonld | text


@dataclass
class PageFacts:
    emails: List[Email] = field(default_factory=list)
    phone: bool = False
    form: bool = False  # a contact form: Shopify's (form_type=contact), or any form with a text box
    hidden: bool = False


def _unescape(text: str) -> str:
    try:
        return html.unescape(text)
    except ValueError:  # a character code thousands of digits long (Python's int() limit)
        return text


def _attrs(raw: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for m in _ATTR_RE.finditer(raw):
        value = next((g for g in m.groups()[1:] if g is not None), "")
        out.setdefault(m.group(1).lower(), _unescape(value).strip())
    return out


def _emails_in(text: str) -> List[str]:
    return [f"{m.group(1)}@{m.group(2)}".lower() for m in _EMAIL_RE.finditer(text)]


def _jsonld_emails(text: str) -> List[str]:
    if len(text) > MAX_JSONLD_CHARS:
        return []
    try:
        stack: List[Any] = [json.loads(text, strict=False)]
    except (ValueError, RecursionError):
        return []
    found: List[str] = []
    seen = 0
    while stack and seen < MAX_JSONLD_NODES:
        node = stack.pop()
        seen += 1
        if isinstance(node, dict):
            value = node.get("email")
            if isinstance(value, str):
                found += _emails_in(value[:512].removeprefix("mailto:"))
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


def _tag_end(text: str, pos: int, no_more: Dict[str, bool]) -> int:
    """Where the tag whose name ended at `pos` ends (the index of its ">"), or -1. `no_more` remembers a quote
    character that does not occur again, so a page of unclosed quotes is still read once."""
    while True:
        m = _TAG_END_RE.search(text, pos)
        if m is None:
            return -1
        quote = m.group(1)
        if quote is None:
            return m.start()
        pos = m.end()
        if not no_more.get(quote):
            close = text.find(quote, pos)
            if close < 0:
                no_more[quote] = True
            else:
                pos = close + 1


def read_page(body: bytes) -> PageFacts:
    """The contacts in one HTML page, as it was served. One pass, forwards only: an unclosed comment, tag or
    script ends the page there, as a browser reads it."""
    text = body.decode("utf-8", "replace")
    facts = PageFacts()
    links: List[str] = []
    ld: List[str] = []
    visible: List[str] = []
    in_form = False
    no_more: Dict[str, bool] = {}
    pos = 0
    while True:
        m = _TAG_RE.search(text, pos)
        visible.append(text[pos:m.start()] if m else text[pos:])
        if m is None:
            break
        if m.group(1):  # a comment
            end = text.find("-->", m.end())
            if end < 0:
                break
            pos = end + 3
            continue
        end = _tag_end(text, m.end(), no_more)
        if end < 0:
            break
        raw, pos = text[m.end():end], end + 1
        name, closing = m.group(3).lower(), bool(m.group(2))
        visible.append("" if name == "wbr" else _TAG_MARK)
        if closing:
            in_form = in_form and name != "form"
            continue
        attrs = _attrs(raw) if "=" in raw else {}
        if name in _SKIPPED:
            end_tag = _SKIPPED[name].search(text, pos)
            if end_tag is None:
                break
            if name == "script" and attrs.get("type", "").lower().startswith("application/ld+json"):
                ld += _jsonld_emails(text[pos:end_tag.start()])
            pos = end_tag.start()
            continue
        href = attrs.get("href", "")
        scheme = href[:7].lower()
        if scheme == "mailto:":
            links += _emails_in(unquote(href[7:].split("?", 1)[0]))
        elif scheme.startswith("tel:"):
            facts.phone = facts.phone or any(c.isdigit() for c in href)
        if "data-cfemail" in attrs or "/cdn-cgi/l/email-protection" in href:
            facts.hidden = True
        if name == "form":
            in_form = True
        elif in_form and (name == "textarea" or (attrs.get("name", "").lower() == "form_type"
                                                 and attrs.get("value", "").lower() == "contact")):
            facts.form = True
    shown = _unescape("".join(visible)).translate(_INVISIBLE)
    facts.hidden = facts.hidden or _AT_RE.search(shown) is not None or _CUT_RE.search(shown) is not None
    seen: Dict[str, str] = {}
    for how, addresses in (("mailto", links), ("jsonld", ld), ("text", _emails_in(shown))):
        for address in addresses:
            seen.setdefault(address, how)
    facts.emails = [Email(a, how) for a, how in list(seen.items())[:MAX_EMAILS_PER_PAGE]]
    return facts


# ── judging an address ──────────────────────────────────────────────────────────────────────────────────────

#: Free and home-internet mailboxes: by name whatever the country ending, and whole domains where the name alone is
#: an ordinary word.
_FREE_NAMES = frozenset({"gmail", "googlemail", "outlook", "hotmail", "yahoo", "ymail", "icloud", "aol", "gmx", "proton",
                         "protonmail", "foxmail", "naver", "daum", "hanmail", "yandex", "comcast", "btinternet", "t-online"})
_FREE_DOMAINS = frozenset({"live.com", "live.co.uk", "live.fr", "live.ca", "live.com.au", "msn.com", "me.com", "mac.com",
                           "web.de", "pm.me", "mail.ru", "mail.com", "qq.com", "163.com", "126.com", "orange.fr"})
_HELPDESK = ("zendesk.com", "gorgias.com", "gorgias.io", "freshdesk.com", "helpscoutapp.com", "helpscout.net", "reamaze.com",
             "richpanel.com", "kustomerapp.com", "intercom-mail.com", "groovehq.com", "front-mail.com")
#: Companies a store's pages name beside itself: how to pay, delivery, returns, reviews, affiliate programs and policy
#: writers. Never the store's own desk.
_OTHER_COMPANIES = frozenset({
    "shop.app", "affirm.com", "afterpay.com", "clearpay.co.uk", "klarna.com", "paypal.com", "sezzle.com", "stripe.com",
    "route.com", "routeapp.io", "loopreturns.com", "returnly.com", "narvar.com", "aftership.com", "usps.com", "ups.com",
    "fedex.com", "dhl.com", "trustpilot.com", "yotpo.com", "judge.me", "google.com", "facebook.com", "instagram.com",
    "goaffpro.com", "uppromote.com", "refersion.com", "termly.io", "iubenda.com", "termsfeed.com",
})
_PLACEHOLDER_DOMAINS = frozenset({"example.com", "example.org", "example.net", "domain.com", "email.com", "yourdomain.com",
                                  "yourstore.com", "yoursite.com", "yourcompany.com", "company.com", "doe.com", "mysite.com", "test.com",
                                  # not the store: the platform's and the tooling's own addresses
                                  "shopify.com", "myshopify.com", "sentry.io", "wixpress.com"})
_NOT_A_TLD = frozenset({"heic", "bmp", "tif", "tiff", "ico", "pdf", "mp4", "png", "jpg", "jpeg", "gif", "webp", "svg", "avif", "css", "js", "json", "html", "woff"})
#: Not customer service: whole words, and beginnings ("wholesaleorders", "press.office", "legalteam").
_NOT_SUPPORT = frozenset({"dpo", "gdpr", "ccpa", "dmca", "pr", "hr", "ir", "media", "trade", "b2b", "billing", "accounts",
                          "finance", "invoice", "invoices", "collab", "collabs", "karriere", "hiring", "mailerdaemon"})
_NOT_SUPPORT_STARTS = ("privacy", "dataprivacy", "dataprotection", "datenschutz", "legal", "compliance", "copyright",
                       "abuse", "security", "press", "marketing", "influencer", "affiliate", "ambassador", "partner",
                       "wholesale", "career", "jobs", "recruit", "investor", "vendor", "supplier", "accounting",
                       "webmaster", "postmaster", "hostmaster", "accessibility", "unsubscribe")
_NO_REPLY = ("noreply", "donotreply", "dontreply")
#: The stand-in in a sample address ("your.email@gmail.com").
_PLACEHOLDER_LOCALS = frozenset({"youremail", "yourname", "youraddress", "you", "name", "firstname", "firstnamelastname",
                                 "johndoe", "janedoe", "example", "user", "username", "test", "xxx"})
_SUPPORT = frozenset({
    "support", "help", "helpdesk", "care", "service", "services", "cs", "customer", "customers", "customercare",
    "customerservice", "customersupport", "customerexperience", "cx", "client", "clientcare", "clientservice",
    "clientservices", "order", "orders", "return", "returns", "refund", "refunds", "kundenservice", "kundendienst",
    "serviceclient", "sav", "atencion", "atencionalcliente", "soporte", "ayuda", "assistenza", "klantenservice",
})
_GENERAL = frozenset({
    "info", "hello", "hi", "hey", "hola", "bonjour", "contact", "contactus", "kontakt", "contacto", "contato", "team",
    "shop", "store", "sales", "mail", "email", "office", "admin", "ask", "enquiries", "enquiry", "inquiries", "inquiry",
    "general", "web", "online", "onlinestore", "ecommerce", "eshop", "webshop",
})
_SECOND_LEVEL = frozenset({"co", "com", "net", "org", "gov", "ac", "edu", "or", "ne"})
_STORE_LABELS = frozenset({
    "www", "shop", "store", "eshop", "webshop", "buy", "online", "m", "en", "int", "intl", "global", "us", "usa", "uk", "gb",
    "eu", "ca", "au", "nz", "sg", "hk", "jp", "kr", "de", "fr", "it", "es", "nl",
})

USABLE = ("own", "brand", "helpdesk", "free")
UNSURE = "unsure"
_ROLES = ("support", "general", "other")
_HOWS = ("mailto", "jsonld", "text")


def _is_suffix(host: str) -> bool:
    """A country's registry level (co.uk) or a platform whose stores are its subdomains (myshopify.com): nobody's own."""
    from services.seller_admission.domain import SELLER_SUFFIXES  # noqa: PLC0415 - it loads the database module

    labels = host.split(".")
    return host in SELLER_SUFFIXES or (len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _SECOND_LEVEL)


def _registered(host: str) -> str:
    """The domain somebody registered: shop.co.uk for mail.shop.co.uk, foo.myshopify.com for itself."""
    labels = host.split(".")
    return ".".join(labels[-3:] if _is_suffix(".".join(labels[-2:])) else labels[-2:])


def store_root(store: str) -> str:
    """The store's own domain, without the usual words a brand puts before it (shop.brand.com, us.brand.com). Any OTHER
    word stays: foo.platform.com may be one of many stores on platform.com, whose addresses are not foo's."""
    root = store
    while True:
        first, _, rest = root.partition(".")
        if first not in _STORE_LABELS or "." not in rest or _is_suffix(rest):
            return root
        root = rest


def _brand(registered: str) -> str:
    """The first word of a domain as a brand writes it in different places: no hyphens, and without one "shop", "get"
    and the like at an end when at least four letters are left."""
    name = registered.partition(".")[0].replace("-", "")
    for affix in ("official", "store", "shop", "get", "the"):
        for bare in (name.removeprefix(affix), name.removesuffix(affix)):
            if bare != name and len(bare) >= 4:
                return bare
    return name


def _same_brand(one: str, other: str) -> bool:
    """Whether two registered domains carry one brand: the same name, or one with its country's letters where the other
    has the country ending (brand.sg and brandsg.com). Only for judging an address the store itself publishes; where a
    redirect may lead is `_is_ours`'s, which asks for exactly the same name.

    Names are all it sees: two companies called brand.sg and brandsg.com cannot be told apart. The other one's desk is
    taken only if the store's own pages show it, and never over the same desk at the store's own domain on that page."""
    def with_country(domain: str) -> Optional[str]:
        name, country = _brand(domain), domain.rpartition(".")[2]
        return name + country if len(country) == 2 and len(name) >= 4 else None

    return _brand(one) == _brand(other) or with_country(one) == _brand(other) or with_country(other) == _brand(one)


def domain_kind(address_domain: str, store: str) -> str:
    d, root = address_domain.removeprefix("www."), store_root(store)
    if d == root or d.endswith(f".{root}"):
        return "own"
    if any(d.endswith(f".{h}") for h in _HELPDESK):
        return "helpdesk"
    if d in _FREE_DOMAINS or _registered(d).partition(".")[0] in _FREE_NAMES:
        return "free"
    return "brand" if _same_brand(_registered(d), root) else UNSURE


def role_of(local: str) -> Optional[str]:
    """support | general | other, or None for a mailbox that is not customer service."""
    local = local.lower()
    pieces = [w for w in re.split(r"[^a-z0-9]+", local) if w]
    whole = "".join(pieces)
    names = {*pieces, whole, *(w.strip("0123456789") for w in (*pieces, whole))}
    if whole in _PLACEHOLDER_LOCALS or any(n in whole for n in _NO_REPLY):
        return None
    if names & _NOT_SUPPORT or any(n.startswith(_NOT_SUPPORT_STARTS) for n in names):
        return None
    if names & _SUPPORT or whole.startswith(("customer", "support", "help")):
        return "support"
    return "general" if names & _GENERAL else "other"


class Pick(NamedTuple):
    address: str
    dom: str
    role: str
    how: str


def candidates(emails: Iterable[Email], store: str) -> List[Pick]:
    """The addresses on a page that may be this store's customer service, the best first and every usable one
    before any unsure one."""
    kinds = (*USABLE, UNSURE)
    ranked: List[Tuple[Tuple[int, int, int, int], Pick]] = []
    for n, email in enumerate(emails):
        local, _, domain = email.address.rpartition("@")
        if domain.rsplit(".", 1)[-1] in _NOT_A_TLD:
            continue
        if any(domain == p or domain.endswith(f".{p}") for p in _PLACEHOLDER_DOMAINS):
            continue
        if domain in _HELPDESK or _is_suffix(domain):
            continue  # the help desk's or the platform's own address, not one of its customers'
        role = role_of(local)
        if role is None:
            continue
        dom = domain_kind(domain, store)
        rank = (int(dom == UNSURE), _ROLES.index(role), kinds.index(dom) * 10 + _HOWS.index(email.how), n)
        ranked.append((rank, Pick(email.address, dom, role, email.how)))
    return [pick for _rank, pick in sorted(ranked)]


# ── addresses and redirects ─────────────────────────────────────────────────────────────────────────────────


class Where(NamedTuple):
    host: str
    prefix: str = ""      # "" or "/en-ca"
    slash: bool = False
    path: str = ""        # where the store moved this page to; then no prefix and no slash
    leads: bool = True    # False: the store sent us to the front of another domain, so its own link ends there too


def _words(text: str) -> Set[str]:
    words = [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w]
    return {*words, *(a + b for a, b in zip(words, words[1:]))}


def _is_help(host: str, path: str) -> bool:
    """Whether an address says of itself that it is a contact or help page: /pages/help, or any page of help.shop.com."""
    below = host.removesuffix(_registered(host))
    if _words(path) & _NEVER_ASKED or _words(below) & _NEVER_ASKED_HOSTS:
        return False
    help_host = below.partition(".")[0] in _HELP_WORDS
    if path == "/":
        return help_host
    return _MOVED_PATH_RE.fullmatch(path) is not None and (help_host or bool(_words(path) & _HELP_WORDS))


def _is_ours(host: str, store: str) -> bool:
    """Whether a host is the store's: on its own domain, or on one of exactly the same name (shop.us, shop.com). A store
    on a subdomain may share that domain with others: then only itself, what is below it and the domain it is a usual
    part of (brand.com for us.brand.com) are its own."""
    if validate_merchant_domain(host) != host:
        return False
    own = store.removeprefix("www.")
    root = store_root(own)
    if host in (own, root, f"www.{root}") or host.endswith(f".{own}"):
        return True
    name, other = (d.partition(".")[0].replace("-", "") for d in (own, _registered(host)))
    return own == _registered(own) and name == other


def page_url(where: Where, page: str) -> str:
    """THE ONLY URL BUILDER: a validated bare hostname and a page constant with, at most, a market subfolder and a
    trailing slash; or the path of a contact page the store moved."""
    if validate_merchant_domain(where.host) != where.host:
        raise ValueError("not a bare public hostname")
    if where.path:
        if page == POLICY_REFUND or page not in PAGES or where.prefix or where.slash or not _is_help(where.host, where.path):
            raise ValueError("not a moved contact page")
        return f"https://{where.host}{where.path}"
    if where.prefix and not (where.prefix[0] == "/" and _LOCALE_RE.fullmatch(where.prefix[1:])):
        raise ValueError("not a market subfolder")
    return f"https://{where.host}{where.prefix}{PAGES[page]}{'/' if where.slash else ''}"


def _sibling(host: str) -> str:
    return host[4:] if host.startswith("www.") else f"www.{host}"


_ERROR_PAGE_RE = re.compile(r"/(?:404|not-found|page-not-found|error)(?:\.html?)?", re.IGNORECASE)


def redirect_target(where: Where, page: str, location: str, store: str = "") -> Any:
    """Where a page's redirect goes: a `Where` for the same page at this store, also on the domain of the same name it
    moved to, or for the place it moved this contact page to; the NAME of another of PAGES; `home` for the store's
    front page or an error page (its way of saying there is no such page); `locked` for Shopify's password page;
    `other_domain` for the same page, or the front, of a store of another name; else `moved`. Only the shape is read;
    `page_url` rebuilds the next URL, always over https.

    The front page of the OTHER of apex/www is not `home`: such a store sends every old address to the front of
    its real host, so the same page is asked there. So it is with the front of the store's new domain."""
    store = store or where.host
    pair = (store, _sibling(store))
    try:
        parsed = urlsplit(location or "")
        port = parsed.port
    except ValueError:
        return CODE_MOVED
    path = parsed.path
    if parsed.scheme or parsed.netloc:
        host = (parsed.hostname or "").lower().rstrip(".")
        path = path or "/"
        if parsed.scheme not in ("https", "http", "") or port not in (None, 443, 80):
            return CODE_MOVED
    else:
        host = where.host
    if not path.startswith("/"):
        return CODE_MOVED
    ours = _is_ours(host, store)
    moved = Where(host, path=path) if ours and page != POLICY_REFUND and _is_help(host, path) else CODE_MOVED
    prefix = ""
    first, _, rest = path[1:].partition("/")
    if _LOCALE_RE.fullmatch(first):
        prefix, path = f"/{first}", f"/{rest}"
    bare = path.rstrip("/")
    known = next((name for name, usual in PAGES.items() if usual == bare), None)
    if where.path:  # a page that moved stays one, whatever its next address looks like, unless it leads back
        if host in pair and known:
            return CODE_LOOP if known == page else known
        return moved
    if host in (where.host, _sibling(where.host)):
        if not bare:
            return CODE_HOME if host == where.host else Where(host, leads=host in pair)
        if bare == "/password":
            return CODE_LOCKED
        if _ERROR_PAGE_RE.fullmatch(bare):
            return CODE_HOME
        if known == page:
            return Where(host, prefix, path.endswith("/"))
        return known if known and host in pair else moved  # by name, a page is asked of the store itself
    if bare not in ("", PAGES[page]):
        return moved
    if ours and store_root(host) == _registered(host):  # a shop's own front door, not its blog or its help site
        return Where(host, prefix, path.endswith("/")) if bare else Where(host, leads=False)
    inside = host.endswith("." + where.host.removeprefix("www."))
    return moved if ours or inside else CODE_OTHER_DOMAIN


# ── the network ─────────────────────────────────────────────────────────────────────────────────────────────


def _host(request: httpx.Request) -> str:
    return request.url.raw_host.decode("ascii")  # `url.host` would turn an xn-- name back into its letters


class GuardedTransport(httpx.AsyncBaseTransport):
    """Refuses, before anything is sent, a request that is not https on the default port to a public host. It
    sits under the robots.txt client too, whose redirects httpx follows by itself."""

    def __init__(self, inner: httpx.AsyncBaseTransport, resolver: Callable[[str], bool]) -> None:
        self._inner = inner
        self._resolver = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url, host = request.url, _host(request)
        if url.scheme != "https" or url.port not in (None, 443) or validate_merchant_domain(host) != host:
            raise httpx.UnsupportedProtocol("not an https request to a bare public hostname", request=request)
        if await asyncio.to_thread(self._resolver, host) is not True:
            raise httpx.ConnectError("the host does not resolve to public addresses only", request=request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class RobotsWatch(httpx.AsyncBaseTransport):
    """One robots.txt read, redirects included, for crawl_politeness's own client. That client allows everything
    after a read that failed, so what the read ended in is kept here, under the host it was asked of, and
    `Reader._gate` closes the store on anything but a COMPLETE 200, a 404 or a 410.

    The body is read here, uncompressed and capped, before the answer is handed on: a 200 whose body breaks off
    is a failed read, and a huge or compressed one never reaches memory. Only /robots.txt is ever asked, also
    when a redirect points somewhere else."""

    def __init__(self, inner: httpx.AsyncBaseTransport, answers: Dict[str, Any]) -> None:
        self._inner = inner
        self._answers = answers
        self._asked: Optional[str] = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._asked = self._asked or _host(request)
        self._answers[self._asked] = "failed"
        if request.url.raw_path != b"/robots.txt":
            raise httpx.UnsupportedProtocol("a robots.txt redirect to another page", request=request)
        request.headers["Accept-Encoding"] = "identity"
        try:
            response = await self._inner.handle_async_request(request)
        except BudgetExhausted:
            self._answers[self._asked] = CODE_BUDGET
            raise
        body = bytearray()
        try:
            if response.status_code == 200:
                if (response.headers.get("content-encoding") or "identity").strip().lower() != "identity":
                    raise httpx.DecodingError("a compressed robots.txt", request=request)
                async for chunk in response.stream:  # type: ignore[union-attr]
                    body += chunk
                    if len(body) > MAX_ROBOTS_BYTES:
                        raise httpx.DecodingError("robots.txt is too long to read whole", request=request)
        finally:
            await response.aclose()
        self._answers[self._asked] = response.status_code
        headers = [(k, v) for k, v in response.headers.multi_items()
                   if k.lower() not in ("content-length", "content-encoding", "transfer-encoding")]
        return httpx.Response(response.status_code, headers=headers, content=bytes(body), request=request)

    async def aclose(self) -> None:
        await self._inner.aclose()


@dataclass
class Fetched:
    code: Any
    body: Optional[bytes] = None
    shopify: bool = False
    other: Optional[str] = None  # with `other_page`: which of PAGES. With `moved`: where to, never printed
    link: Optional[str] = None  # with a body: the address OF THE STORE ITSELF that opens this page, if there is one
    followed: bool = False  # with a body: read where the store had moved it


@dataclass
class Shown:
    """What one page that answered 200 showed, for the job that saves it. Never printed: it holds addresses."""

    url: Optional[str]  # the store's own address of this page; None when it has none that leads here
    picks: List["Pick"]
    other: bool  # a way to reach the store that is no readable address: one hidden from bots, a phone link, a form

    @property
    def contact(self) -> bool:
        """Any way to reach the store."""
        return bool(self.picks) or self.other


class Reader:
    """Asks a store for one of PAGES. Every rule about WHETHER and WHEN a request goes out is here or below."""

    def __init__(self, client: httpx.AsyncClient, pacer: RequestPacer, breaker: crawl_ip_throttle.IpThrottleBreaker,
                 robots: Dict[str, Any]) -> None:
        self._client, self._pacer, self._breaker, self._robots = client, pacer, breaker, robots
        self._agent = crawl_identity.robots_user_agent(crawl_identity.DECLARED_USER_AGENT)
        self.home: Dict[str, str] = {}  # store -> the host that answered: itself, or its sibling after a redirect
        self._hosts: Dict[str, Set[str]] = {}  # store -> every host asked for it
        self._moved_pages: Dict[str, Set[Tuple[str, str]]] = {}  # store -> the moved pages asked
        self._help_refusals = 0  # in this run, by a help site on a host of its own
        self._spent = False  # the pacer refused a slot past the deadline: it does so BEFORE the deadline passes

    def ended(self) -> Optional[str]:
        """Why no further request may go out in this run, else None."""
        if self._breaker.tripped:
            return CODE_IP_THROTTLED
        return CODE_BUDGET if self._spent or self._pacer.expired() else None

    async def _gate(self, where: Where, url: str) -> Optional[str]:
        """None when the request may go out now; else the code to record."""
        code: Optional[str] = None
        try:
            await asyncio.wait_for(
                crawl_politeness.before_request(url, user_agent=self._agent, max_wait=POLITE_MAX_WAIT_S),
                POLITE_MAX_WAIT_S + TOTAL_TIMEOUT_S)
        except crawl_politeness.RobotsDisallowed:
            code = CODE_ROBOTS_DISALLOWED
        except crawl_politeness.CrawlPaced:
            code = "held"
        except asyncio.TimeoutError:
            code = CODE_ROBOTS_UNREAD
        answer = self._robots.get(where.host)
        self._spent = self._spent or answer == CODE_BUDGET
        if self.ended():
            return self.ended()
        if code != CODE_ROBOTS_DISALLOWED and answer not in (200, 404, 410):
            return CODE_ROBOTS_UNREAD
        return code

    async def _get(self, url: str) -> Tuple[Any, str, Optional[bytes], Any]:
        self._client.cookies.clear()
        async with self._client.stream("GET", url, headers=_HEADERS) as response:
            status, headers = response.status_code, response.headers
            crawl_politeness.note_response(url, status, retry_after=headers.get("retry-after"), headers=headers)
            if crawl_ip_throttle.is_challenge(crawl_ip_throttle.capture_throttle_headers(headers)):
                return "challenge", "", None, headers
            if status != 200:
                return status, headers.get("location") or "", None, headers
            if (headers.get("content-encoding") or "identity").strip().lower() != "identity":
                return "encoded_body", "", None, headers
            if "html" not in (headers.get("content-type") or "").lower():
                return "not_html", "", None, headers
            body = bytearray()
            async for chunk in response.aiter_raw(_READ_CHUNK_BYTES):
                body += chunk
                if len(body) >= MAX_BODY_BYTES:
                    break  # leaving the block closes the stream
            return 200, "", bytes(body[:MAX_BODY_BYTES]), headers

    async def page(self, store: str, page: str) -> Fetched:
        pair = (store, _sibling(store))
        where = Where(self.home.get(store, store))
        usual = {*pair, where.host}  # the hosts asked for this page at its usual place
        shopify, moved_to = False, None
        link: Optional[str] = None  # the store's own address that sent us on to where we are
        guessed = False  # sent to the front of a new domain, where nobody said that this page exists
        hosts = self._hosts.setdefault(store, {store})
        moved_pages = self._moved_pages.setdefault(store, set())

        def end(code: Any, other: Optional[str] = None) -> Fetched:
            # A moved page that gave nothing is a page that moved, and one that could not be read says nothing. Only a
            # refusal by a host of the store's usual pages, or one of our own limits, ends more than that.
            if guessed and code in _NO_PAGE:
                code = CODE_MOVED_UNREAD
            if where.path and code not in (CODE_BUDGET, CODE_IP_THROTTLED, CODE_OTHER_PAGE):
                if code in _NO_PAGE or code in (CODE_MOVED, CODE_ROBOTS_DISALLOWED):
                    code, other = CODE_MOVED, moved_to
                elif code in _GO_ON or where.host not in usual:
                    self._help_refusals += code in (429, "challenge")  # what ends a run (`IpThrottleBreaker`)
                    code, other = CODE_MOVED_UNREAD, moved_to
            return Fetched(code, shopify=shopify, other=other)

        for _hop in range(1 + MAX_REDIRECTS):
            try:
                if self.ended():
                    return end(self.ended())
                url = page_url(where, page)
                if not where.path and where.host in pair:
                    link = page_url(Where(where.host), page)
                refused = await self._gate(where, url)
                if refused is not None:
                    return end(refused)
                code, location, body, headers = await asyncio.wait_for(self._get(url), TOTAL_TIMEOUT_S)
            except BudgetExhausted:
                self._spent = True
                return end(CODE_BUDGET)
            except (asyncio.TimeoutError, httpx.TimeoutException):
                return end("timeout")
            except httpx.HTTPError:
                return end("http_error")
            shopify = shopify or shopify_edge_pacer.looks_shopify_served(headers)
            if code not in _REDIRECT_STATUSES:
                if not where.path and where.host in pair:
                    self.home[store] = where.host
                if code != 200:
                    return end(code)
                return Fetched(code, body, shopify, link=link, followed=bool(where.path) or where.host not in pair)
            target = redirect_target(where, page, location, store)
            if target in PAGES:
                return end(CODE_OTHER_PAGE, target)
            if not isinstance(target, Where):
                return end(target, location if target == CODE_MOVED else None)
            if target._replace(leads=True) == where._replace(leads=True):
                break
            if target.path:
                if not where.path:  # its own next hops are the same page
                    asked = (target.host, target.path.rstrip("/"))
                    if asked in moved_pages:
                        return end(CODE_MOVED, location)
                    if len(moved_pages) >= MAX_MOVED_PAGES_PER_STORE:
                        return end(CODE_MOVED_UNREAD, location)
                    moved_pages.add(asked)
                if target.host not in usual and self._help_refusals >= MAX_HELP_REFUSALS:
                    return end(CODE_MOVED_UNREAD, location)
                moved_to = location
            else:
                usual.add(target.host)
            if target.host not in hosts and len(hosts) >= MAX_HOSTS_PER_STORE:
                return end(CODE_MOVED_UNREAD if target.path else CODE_OTHER_DOMAIN, location)
            hosts.add(target.host)
            if not target.leads:
                link, guessed = None, True
            where = target
        return end(CODE_LOOP)


# ── one store ───────────────────────────────────────────────────────────────────────────────────────────────


def empty_row(domain: Optional[str], out: str) -> Dict[str, Any]:
    return {"d": domain, "out": out, "shopify": False, "pages": {}, "email": None, "agree": None, "returns_page": None,
            "phone": False, "form": False, "hidden": False, "followed": False, "err": None}


def outcome(row: Dict[str, Any]) -> str:
    codes = list(row["pages"].values())
    if row["email"] is not None:
        return "email" if row["email"]["dom"] != UNSURE else "email_unsure"
    if row["err"] is not None:
        return "unread"
    for key, out in (("hidden", "hidden_email"), ("form", "form"), ("phone", "phone")):
        if row[key]:
            return out
    if any(row["pages"].get(p) in (CODE_MOVED, CODE_MOVED_UNREAD) for p in CONTACT_PAGES):
        return "moved"
    if 200 in codes:
        return "nothing"
    return "closed" if CODE_ROBOTS_DISALLOWED in codes else "no_page"


async def check_store(reader: Reader, store: str, shown: Optional[Dict[str, Shown]] = None,
                      enough: Optional[Callable[[str, Dict[str, Shown]], Awaitable[bool]]] = None) -> Dict[str, Any]:
    """One store's row. `shown`, when given, is filled with what each page that answered 200 showed. The usual contact
    pages are asked until `enough(store, shown)`; without it, until any page has a usable address."""
    row = empty_row(store, "unread")
    pages: Dict[str, Any] = row["pages"]
    found: Dict[str, List[Pick]] = {}  # page -> its candidates, the best first
    asked_for: List[str] = []  # pages another page redirected to
    moved_to: Dict[str, Optional[str]] = {}

    def usable(page: str) -> List[str]:
        return [pick.address for pick in found.get(page, ()) if pick.dom != UNSURE]

    async def ask(page: str) -> bool:
        """Read one page into the row. False: no further request to this store."""
        got = await reader.page(store, page)
        code = got.code
        if code == CODE_OTHER_PAGE and got.other is not None:
            asked_for.append(got.other)
        if code == CODE_MOVED:
            moved_to[page] = got.other
            if page in CONTACT_PAGES and got.other == moved_to.get(POLICY_CONTACT, ""):
                code = CODE_HOME  # this store sends every address it does not know to one place
        pages[page] = code
        row["shopify"] = row["shopify"] or got.shopify
        if code not in _GO_ON or code == CODE_LOOP:
            row["err"] = row["err"] or str(code)
        if got.body is not None:
            row["followed"] = row["followed"] or got.followed
            facts = await asyncio.to_thread(read_page, got.body)
            row["phone"] = row["phone"] or facts.phone
            row["hidden"] = row["hidden"] or facts.hidden
            row["form"] = row["form"] or (facts.form and page in CONTACT_PAGES)
            found[page] = candidates(facts.emails, store)
            if shown is not None:
                # The link has no market subfolder, though this crawler was sent to one: the store picks the buyer's own.
                shown[page] = Shown(got.link, found[page], facts.phone or facts.hidden or facts.form)
        return code in _GO_ON

    def next_page() -> Optional[str]:
        # Worked out again after every answer: a closed policy page says nothing about what the store runs on, so
        # a Shopify store may only be recognised by the next one.
        usual = SHOPIFY_CONTACT_PAGES if row["shopify"] else OTHER_CONTACT_PAGES
        return next((p for p in (*asked_for, *usual) if p not in pages), None)

    async def ask_all() -> None:
        if not await ask(POLICY_CONTACT):
            return
        if row["shopify"] or pages[POLICY_CONTACT] in (200, CODE_ROBOTS_DISALLOWED):
            going_on = await ask(POLICY_REFUND)
            code = pages[POLICY_REFUND]
            row["returns_page"] = True if code == 200 else False if code in _NO_PAGE else None
            if not going_on:
                return
        while not (await enough(store, shown) if enough and shown is not None else any(usable(p) for p in pages)):
            page = next_page()
            if page is None or not await ask(page):
                return

    await ask_all()
    # The first page asked that has a usable address, else the first that has any.
    page = next((p for p in found if usable(p)), next((p for p in found if found[p]), None))
    if page is not None:
        best = found[page][0]
        row["email"] = {"page": page, "dom": best.dom, "role": best.role, "how": best.how}
    contact, refund = usable(POLICY_CONTACT), usable(POLICY_REFUND)
    row["agree"] = bool(set(contact) & set(refund)) if contact and refund else None
    row["out"] = outcome(row)
    return row


# ── the run ─────────────────────────────────────────────────────────────────────────────────────────────────


def summarize(rows: Sequence[Dict[str, Any]], requests: int, stopped: Optional[str]) -> Dict[str, Any]:
    totals: Dict[str, Any] = {"domains": len(rows)}
    count = {out: sum(1 for r in rows if r["out"] == out) for out in OUTCOMES}
    totals["asked"] = len(rows) - count["not_asked"] - count["invalid"]
    totals["answered"] = len(rows) - sum(count[out] for out in _NOT_ANSWERED)
    totals.update(count)
    for key in ("shopify", "returns_page", "phone", "form", "hidden", "followed"):
        totals[f"has_{key}"] = sum(1 for r in rows if r[key] is True)
    totals["agree"] = sum(1 for r in rows if r["agree"] is True)
    totals["disagree"] = sum(1 for r in rows if r["agree"] is False)
    for key, names in (("page", tuple(PAGES)), ("dom", USABLE), ("role", _ROLES)):
        totals[f"email_{key}"] = {n: sum(1 for r in rows if r["out"] == "email" and r["email"][key] == n) for n in names}
    errors: Dict[str, int] = {}
    for r in rows:
        if r["out"] == "unread":
            errors[r["err"]] = errors.get(r["err"], 0) + 1
    totals["unread_why"] = dict(sorted(errors.items()))
    totals.update(requests=requests, stopped=stopped)
    return totals


def _line(prefix: str, payload: Dict[str, Any]) -> str:
    return prefix + json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


def _default_transport() -> httpx.AsyncBaseTransport:
    inner = httpx.AsyncHTTPTransport()
    return crawl_identity.crawl_transport(inner) or inner


class Save(Protocol):
    """What a run that keeps its findings does with each store."""

    async def enough(self, store: str, shown: Dict[str, Shown]) -> bool:
        """No further page needs to be asked."""

    async def __call__(self, store: str, row: Dict[str, Any], shown: Dict[str, Shown]) -> bool:
        """Keep one store that was read. False ends the run: nothing more could be saved."""


def cut_short(row: Dict[str, Any]) -> bool:
    """OUR limits ended this store's read, so it says nothing about the store."""
    return any(code in (CODE_BUDGET, CODE_IP_THROTTLED) for code in row["pages"].values())


async def run(
    planned: Sequence[Optional[str]],
    *,
    out: Callable[[str], None],
    save: Optional[Save] = None,
    budget_s: float = DEFAULT_BUDGET_S,
    transport_factory: Callable[[], httpx.AsyncBaseTransport] = _default_transport,
    resolver: Callable[[str], bool] = resolves_only_public,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Dict[str, Any]:
    """Check the planned stores in order and print the plan, the rows, the totals and the done line. This job itself
    passes no `save`; jobs/store_support_contact_refresh.py does."""
    out(_line(PLAN_PREFIX, {
        "domains": len(planned), "max_requests": MAX_REQUESTS_PER_STORE * sum(1 for d in planned if d is not None),
        "pace_seconds": MIN_REQUEST_INTERVAL_S, "budget_seconds": budget_s}))
    pacer = RequestPacer(clock=clock, sleep=sleep, deadline=clock() + budget_s)
    breaker = crawl_ip_throttle.StagedIpThrottleBreaker(  # no cool-down: the first trip ends the run
        trip_hosts=THROTTLED_HOSTS_STOP, window_seconds=REFUSED_WINDOW_S, challenge_trip_hosts=CHALLENGED_HOSTS_STOP,
        challenge_window_seconds=REFUSED_WINDOW_S, cooldown_seconds=0)
    robots: Dict[str, Any] = {}

    def wire() -> httpx.AsyncBaseTransport:
        # The guard is outermost: a refused request takes no slot. EVERY request takes the shared Shopify-edge
        # slot here, whatever the store runs on, so this job never teaches crawl_politeness which hosts are
        # Shopify's (it would take a second slot for them).
        return GuardedTransport(PacedTransport(transport_factory(), pacer, shopify_edge=True), resolver)

    factory = crawl_politeness.ROBOTS_TRANSPORT_FACTORY.set(lambda: RobotsWatch(wire(), robots))
    rows: List[Dict[str, Any]] = []
    stopped: Optional[str] = None
    try:
        with crawl_ip_throttle.installed(breaker):
            async with httpx.AsyncClient(transport=wire(), timeout=REQUEST_TIMEOUT_S, follow_redirects=False,
                                         trust_env=False) as client:
                reader = Reader(client, pacer, breaker, robots)
                for store in planned:
                    if store is None:
                        row = empty_row(None, "invalid")
                    elif stopped == CODE_NOT_SAVED or reader.ended():
                        row = empty_row(store, "not_asked")
                    else:
                        shown: Dict[str, Shown] = {}
                        try:
                            row = await check_store(reader, store, shown, save.enough if save is not None else None)
                        except Exception as exc:  # noqa: BLE001 - one store's failure never stops the run
                            row = empty_row(store, "unread")
                            row["err"] = f"crashed_{type(exc).__name__}"
                        if save is not None and not cut_short(row) and not await save(store, row, shown):
                            stopped = stopped or CODE_NOT_SAVED
                    if row["out"] == "not_asked" or cut_short(row):
                        stopped = stopped or reader.ended() or row["err"]
                    rows.append(row)
                    out(_line(ROW_PREFIX, row))
    finally:
        crawl_politeness.ROBOTS_TRANSPORT_FACTORY.reset(factory)
    totals = summarize(rows, len(pacer.starts), stopped)
    out(_line(SUM_PREFIX, totals))
    out(DONE_LINE)
    return totals


@asynccontextmanager
async def _database() -> AsyncIterator[None]:
    """The process database, for the shared crawl budget and the directory. Connects only if nothing has."""
    from db.database import database  # noqa: PLC0415 - nothing before this needs it
    from utils.database_readiness import connect_database_with_timeout  # noqa: PLC0415

    connected_here = not database.is_connected
    if connected_here:
        await connect_database_with_timeout(DB_CONNECT_TIMEOUT_S, db=database)
    try:
        yield
    finally:
        if connected_here:
            await database.disconnect()


async def _directory() -> List[str]:
    from jobs.merchant_protocol_profile_census import read_directory_domains  # noqa: PLC0415

    return await read_directory_domains()


def sample_of(planned: Sequence[Optional[str]], size: int) -> List[Optional[str]]:
    """`size` of the valid domains, the same ones every time and in no order a name could bias: by the sha256 of
    the name."""
    domains = [d for d in planned if d is not None]
    return sorted(domains, key=lambda d: hashlib.sha256(d.encode()).hexdigest())[:size]


def crawl_refusal() -> Optional[str]:
    """Why this process may not read any store's pages, else None. The docstring's list, less the switch and the
    database."""
    if not str(os.getenv(CLOUD_JOB_ENV) or "").strip():
        return "not_a_cloud_job store pages are read from the crawl network only"
    if not shopify_edge_pacer.enabled():
        return f"shared_pacer_off set {shopify_edge_pacer.ENABLED_ENV}"
    if not crawl_politeness._robots_enabled():
        return "robots_off CRAWL_ROBOTS_ENABLED must not be off"
    return None


async def amain(args: Any, *, out: Callable[[str], None], database: Callable[[], Any] = _database,
                directory: Callable[[], Awaitable[List[str]]] = _directory, **seams: Any) -> int:
    def refuse(why: str) -> int:
        out(f"{REFUSED_PREFIX}{why}; nothing was read")
        return EXIT_REFUSED

    listed = bool(args.domains.strip() or args.domains_file)
    if listed == bool(args.from_directory):
        return refuse("sources give either --from-directory or --domains/--domains-file")
    if not 0 < args.budget_seconds <= MAX_BUDGET_S:
        return refuse("bad_budget")
    if args.sample is not None and not 0 < args.sample <= MAX_DOMAINS:
        return refuse(f"bad_sample it must be 1 to {MAX_DOMAINS}")
    why = crawl_refusal()
    if why:
        return refuse(why)
    planned: List[Optional[str]] = []
    if listed:
        text: Optional[str] = None
        if args.domains_file:
            try:
                with open(args.domains_file, "rb") as handle:
                    raw = handle.read(MAX_DOMAINS_FILE_BYTES + 1)
                if len(raw) > MAX_DOMAINS_FILE_BYTES:
                    raise ValueError("too large")
                text = raw.decode("utf-8")
            except (OSError, ValueError):
                return refuse("domains_file_unreadable")
        planned = plan_domains(split_entries(args.domains, text))
    async with _refusable(database()) as failed:
        if failed:
            return refuse(f"database_unavailable error_type={failed}")
        if args.from_directory:
            try:
                planned = plan_directory(await directory())
            except Exception as exc:  # noqa: BLE001 - a line and an exit code, never a traceback
                return refuse(f"directory_unreadable error_type={type(exc).__name__}")
        if args.sample is not None:
            planned = sample_of(planned, args.sample)
        if not planned:
            return refuse("no_domains")
        if len(planned) > MAX_DOMAINS:
            return refuse(f"too_many_domains n={len(planned)} max={MAX_DOMAINS} use --sample")
        totals = await run(planned, out=out, budget_s=args.budget_seconds, **seams)
        return EXIT_PARTIAL if totals["stopped"] else EXIT_OK


@asynccontextmanager
async def _refusable(manager: Any) -> AsyncIterator[Optional[str]]:
    """Enter `manager`; when ENTERING fails, yield the error's type name instead of raising."""
    try:
        await manager.__aenter__()
    except Exception as exc:  # noqa: BLE001 - reported as a refusal
        yield type(exc).__name__
        return
    try:
        yield None
    finally:
        await manager.__aexit__(None, None, None)


def is_enabled() -> bool:
    return str(os.getenv(FLAG) or "").strip().lower() in ("1", "true", "on", "yes")


@contextmanager
def quiet_http_logs() -> Iterator[None]:
    quieted = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    for name in quieted:  # they log every request URL at INFO
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        yield
    finally:
        for name, level in quieted.items():
            logging.getLogger(name).setLevel(level)


def _print(line: str) -> None:
    print(line, flush=True)


def main(argv: Optional[List[str]] = None, *, out: Callable[[str], None] = _print, **seams: Any) -> int:
    # The switch comes first: off means no argument parsing, no file, no database, no socket.
    if not is_enabled():
        out(DISABLED_LINE)
        return EXIT_OK

    import argparse  # noqa: PLC0415 - only the CLI needs it

    parser = argparse.ArgumentParser(
        prog="python -m jobs.store_support_contact_check",
        description="Count how many stores publish a customer service contact, and where. Stores nothing and prints "
        f"no address. At most {MAX_DOMAINS} stores per run.")
    parser.add_argument("--domains", default="", help="comma-separated bare hostnames")
    parser.add_argument("--domains-file", default="", help="a file with one bare hostname per line")
    parser.add_argument("--from-directory", action="store_true", help="the merchant directory's domains, from the database")
    parser.add_argument("--sample", type=int, default=None, help="check only this many of them (always the same ones)")
    parser.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_S,
                        help="start no request this long after the first (default %(default)s)")
    args = parser.parse_args(argv)
    with quiet_http_logs():
        return asyncio.run(amain(args, out=out, **seams))


if __name__ == "__main__":
    sys.exit(main())
