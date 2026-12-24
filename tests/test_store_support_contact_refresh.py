"""jobs/store_support_contact_refresh and db/store_support_contacts: which stores are read, and what is kept.

The job runs through its own entry point (`main`) against the check's fake network (an httpx MockTransport under the
real guard, robots, pacing and politeness layers) and a real SQLite table built from migration 343. No socket is
opened and no name is resolved. The table on Postgres: tests/test_store_support_contacts_postgres.py.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Sequence

import dns.exception
import dns.name
import dns.resolver
import httpx
import pytest

from db import store_support_contacts as contacts
from db.database import IS_POSTGRES, database
from jobs import store_support_contact_check as check
from jobs import store_support_contact_refresh as job
from services import shopify_edge_pacer
from tests import store_support_contact_cases as cases
from tests.test_store_support_contact_check import (  # noqa: F401 - `_env` is the fixture that arms the crawl layers
    A, B, CONTACT_POLICY, REFUND_POLICY, Net, _env, answer, page, redirect, shopify,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm")
C = "shop-c.example"
HELP = "help@shop-a.example"


@pytest.fixture(autouse=True)
def _table(monkeypatch):
    monkeypatch.setenv(job.FLAG, "on")
    monkeypatch.delenv(check.FLAG)  # the check's own switch is not this job's

    async def fresh():
        await database.connect()
        try:
            await database.execute(cases.DROP)
            await cases.apply_343()
        finally:
            await database.disconnect()

    asyncio.run(fresh())


def on_db(coroutine_function, *args: Any, **kwargs: Any) -> Any:
    async def go():
        await database.connect()
        try:
            return await coroutine_function(*args, **kwargs)
        finally:
            await database.disconnect()

    return asyncio.run(go())


class Ran:
    def __init__(self, code: int, lines: List[str]) -> None:
        self.code, self.lines, self.text = code, lines, "\n".join(lines)
        sums = [json.loads(x[len(job.SUM_PREFIX):]) for x in lines if x.startswith(job.SUM_PREFIX)]
        self.sum = sums[0] if sums else None


@pytest.fixture
def refresh(monkeypatch):
    def go(net: Net, *argv: str, directory: Sequence[str] = (A,), ordered: Sequence[str] = (),
           lately_ordered: Sequence[str] = (), **seams: Any) -> Ran:
        monkeypatch.setattr(shopify_edge_pacer, "acquire", net.shared_slot)
        check.crawl_politeness.reset_for_tests()

        async def _directory():
            return list(directory)

        async def _ordered(lately: bool = False):
            return list(lately_ordered if lately else ordered)

        lines: List[str] = []
        seams = {"directory": _directory, "ordered_at": _ordered, "transport_factory": lambda: httpx.MockTransport(net.handler),
                 "resolver": lambda host: True, "mail": lambda domain: True, "clock": lambda: net.now, "sleep": net.sleep, **seams}
        return Ran(job.main(list(argv), out=lines.append, **seams), lines)

    return go


def saved(host: str = A) -> Dict[str, Any]:
    return on_db(cases.row, host)


# ── when it may run ─────────────────────────────────────────────────────────────────────────────────────────


def test_off_by_default_reads_nothing(monkeypatch, refresh):
    monkeypatch.delenv(job.FLAG)
    net = Net()
    ran = refresh(net, "--no-such-argument")
    assert (ran.code, ran.lines, net.requests) == (0, [job.DISABLED_LINE], [])


def test_the_checks_switch_does_not_turn_saving_on(monkeypatch, refresh):
    monkeypatch.delenv(job.FLAG)
    monkeypatch.setenv(check.FLAG, "on")
    assert refresh(Net()).lines == [job.DISABLED_LINE]


@pytest.mark.parametrize("env,value,why", [
    (check.CLOUD_JOB_ENV, None, "not_a_cloud_job"), ("CRAWL_SHOPIFY_EDGE_PACER_ENABLED", None, "shared_pacer_off"),
    ("CRAWL_ROBOTS_ENABLED", "off", "robots_off")])
def test_the_checks_own_refusals_apply(monkeypatch, refresh, env, value, why):
    monkeypatch.delenv(env, raising=False) if value is None else monkeypatch.setenv(env, value)
    net = Net()
    ran = refresh(net)
    assert ran.code == 2 and ran.lines[0].startswith(f"{job.REFUSED_PREFIX}{why}") and net.requests == []


@pytest.mark.parametrize("argv,why", [(("--limit", "0"), "bad_limit"), (("--limit", "301"), "bad_limit"),
                                      (("--budget-seconds", "0"), "bad_budget"),
                                      (("--limit", "1", "--domains", f"{A},{B}"), "too_many_domains")])
def test_bad_arguments_read_nothing(refresh, argv, why):
    net = Net()
    ran = refresh(net, *argv)
    assert ran.code == 2 and why in ran.lines[0] and net.requests == []


def test_no_table_means_no_store_is_read(refresh):
    on_db(database.execute, cases.DROP)
    net = Net()
    ran = refresh(net)
    assert ran.code == 2 and "table_unreadable store_support_contacts" in ran.lines[0] and net.requests == []


def test_an_unreadable_store_list_reads_nothing(refresh):
    async def broken(_lately):
        raise RuntimeError("no such table: secret detail")

    net = Net()
    ran = refresh(net, directory=(), **{"ordered_at": broken})
    assert ran.code == 2 and ran.lines == [f"{job.REFUSED_PREFIX}stores_unreadable error_type=RuntimeError; nothing was read"]
    assert net.requests == []


# ── what is kept ────────────────────────────────────────────────────────────────────────────────────────────


def test_a_store_with_an_email_and_a_contact_page(refresh):
    ran = refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    kept = saved()
    assert ran.code == 0
    assert {k: kept[k] for k in ("email", "email_domain", "email_role", "email_page", "page_url", "outcome", "withheld_at")} == {
        "email": HELP, "email_domain": "own", "email_role": "support", "email_page": "policy_contact",
        "page_url": f"https://{A}{CONTACT_POLICY}", "outcome": "email", "withheld_at": None}
    assert kept["checked_at"] == kept["tried_at"] is not None
    assert ran.sum == {"due": 1, "left": 0, "saved": 1, "with_email": 1, "with_page": 1, "with_neither": 0, "kept": 0, "failed": 0,
                       "no_mail": 0, "mail_unknown": 0}


def test_no_address_is_ever_printed_or_logged(refresh, caplog):
    ran = refresh(Net({CONTACT_POLICY: shopify(f"{HELP} jane.doe@gmail.com"), REFUND_POLICY: shopify("returns@shop-a.example")}))
    assert saved()["email"] == HELP
    assert "@" not in ran.text and "@" not in caplog.text


@pytest.mark.parametrize("address,dom,role", [
    ("shop.a.example@gmail.com", "free", "general"), ("thecrew@shop-a.example", "own", "other"),
    ("maria.sales@shop-a.example", "own", "general"), ("info-shop@parent-company.example", "unsure", "general")])
def test_an_address_the_store_publishes_is_kept_whatever_it_looks_like(refresh, address, dom, role):
    refresh(Net({CONTACT_POLICY: shopify(address)}))
    kept = saved()
    assert (kept["email"], kept["email_domain"], kept["email_role"]) == (address, dom, role)
    assert kept["page_url"] == f"https://{A}{CONTACT_POLICY}"
    assert on_db(contacts.contact_for, A)["email"] == address


@pytest.mark.parametrize("address", [
    "help@affirm.com", "support@mail.route.com", "support@termly.io", "support@goaffpro.com", "press@shop-a.example", "privacy@parent-company.example",
    "noreply@shop-a.example", "support@zendesk.com", "support@square.site", "you@example.com"])
def test_an_address_that_is_not_the_stores_desk_keeps_the_page_alone(refresh, address):
    refresh(Net({CONTACT_POLICY: shopify(f'{address} <a href="tel:+15550100">Call</a>')}))
    kept = saved()
    assert kept["email"] is None and kept["email_role"] is None and kept["page_url"] == f"https://{A}{CONTACT_POLICY}"


@pytest.mark.parametrize("first", ["jane@shop-a.example", "maria.sales@shop-a.example", "shop.a.support@gmail.com",
                                   "support@parent-company.example"])
@pytest.mark.parametrize("where", [REFUND_POLICY, "/pages/contact", "/pages/contact-us"])
def test_a_sure_address_on_a_later_page_wins(refresh, first, where):
    refresh(Net({CONTACT_POLICY: shopify(first), where: shopify("info@shop-a.example")}))
    assert saved()["email"] == "info@shop-a.example"


def test_a_desk_on_a_domain_with_the_country_in_its_name_beats_a_free_mailbox(refresh):
    store = "lumenleaf.sg"
    net = Net({(store, REFUND_POLICY): shopify("jane.tan@gmail.com"), (store, "/pages/contact"): shopify("support@lumenleafsg.com")})
    refresh(net, "--domains", store)
    row = saved(store)
    assert (row["email"], row["email_domain"], row["email_page"]) == ("support@lumenleafsg.com", "brand", "pages_contact")
    assert net.pages(store)[-1] == "/pages/contact"  # sure, so nothing more was asked


def test_two_companies_whose_names_differ_by_the_country_cannot_be_told_apart(refresh):
    """The limit of the rule above, as it is: a page that shows only the other company's desk gives that one."""
    store, own, other = "lumenleaf.sg", "support@lumenleaf.sg", "support@lumenleafsg.com"
    for shown, kept in ((f"{other} {own}", own), (other, other)):
        refresh(Net({(store, CONTACT_POLICY): shopify(shown)}), "--domains", store)
        assert saved(store)["email"] == kept


def test_a_sure_address_beats_a_published_one_on_the_same_page(refresh):
    refresh(Net({CONTACT_POLICY: shopify('<a href="mailto:maria.sales@shop-a.example">x</a> info@shop-a.example')}))
    assert saved()["email"] == "info@shop-a.example"


def test_with_no_sure_address_the_first_page_in_order_wins(refresh):
    refresh(Net({CONTACT_POLICY: shopify("thecrew@shop-a.example"), REFUND_POLICY: shopify("desk@parent-company.example"),
                 "/pages/contact": shopify("shop.a@gmail.com")}))
    assert (saved()["email"], saved()["email_page"]) == ("thecrew@shop-a.example", "policy_contact")


def test_a_sure_address_ends_the_reading_and_a_published_one_does_not(refresh):
    sure, published = Net({CONTACT_POLICY: shopify(HELP)}), Net({CONTACT_POLICY: shopify("thecrew@shop-a.example")})
    refresh(sure)
    refresh(published, "--domains", A)
    paths = [[r.url.path for r in n.requests if r.url.path != "/robots.txt"] for n in (sure, published)]
    assert paths == [[CONTACT_POLICY, REFUND_POLICY], [CONTACT_POLICY, REFUND_POLICY, "/pages/contact", "/pages/contact-us"]]


@pytest.mark.parametrize("local,plain", [
    ("support", True), ("eu.support", True), ("customer-service", True), ("customerhelp", True), ("cs2", True), ("shopa", True),
    ("shopa.help", True), ("info.us", True), ("maria.sales", False), ("cs.lewis", False), ("hi.nguyen", False), ("hieu", False),
    ("helpman", False), ("john-order", False), ("jane", False), ("neighborservices", False), ("123", False),
    ("sales", False), ("shopa.sales", False), ("globalsales", False), ("shopaglobal.sales", False)])
def test_which_mailbox_names_are_plain(local, plain):
    assert job.is_plain(local, A) is plain


@pytest.mark.parametrize("sales", ["sales", "shopaglobal.sales"])
def test_a_sales_desk_never_beats_the_support_address_of_a_policy(refresh, sales):
    refresh(Net({CONTACT_POLICY: shopify("shopausa.cs@shop-a.example"), REFUND_POLICY: shopify("shopausa.cs@shop-a.example"),
                 "/pages/contact": shopify(f"{sales}@shop-a.example")}))
    assert (saved()["email"], saved()["email_page"]) == ("shopausa.cs@shop-a.example", "policy_contact")


def test_a_general_desk_on_a_later_page_beats_a_sales_desk(refresh):
    refresh(Net({CONTACT_POLICY: shopify("sales@shop-a.example"), REFUND_POLICY: shopify("hello@shop-a.example")}))
    assert saved()["email"] == "hello@shop-a.example"


def test_a_sales_desk_is_kept_when_the_store_publishes_nothing_else(refresh):
    refresh(Net({CONTACT_POLICY: shopify("sales@shop-a.example"), REFUND_POLICY: shopify("Returns")}))
    assert (saved()["email"], saved()["email_role"]) == ("sales@shop-a.example", "general")


def test_an_address_hidden_from_bots_keeps_the_page_alone(refresh):
    refresh(Net({CONTACT_POLICY: shopify('<a href="/cdn-cgi/l/email-protection#ab" data-cfemail="ab">[email protected]</a>')}))
    kept = saved()
    assert kept["email"] is None and kept["page_url"] == f"https://{A}{CONTACT_POLICY}"


@pytest.mark.parametrize("body", ['<a href="tel:+15550100">Call</a>', "<form><textarea></textarea></form>"])
def test_a_page_with_a_phone_or_a_form_is_kept(refresh, body):
    refresh(Net({CONTACT_POLICY: shopify("none", 404), "/pages/contact": shopify(body)}))
    assert saved()["page_url"] == f"https://{A}/pages/contact"


def test_a_page_that_shows_no_way_to_reach_the_store_is_not_kept(refresh):
    ran = refresh(Net({CONTACT_POLICY: shopify("Nothing here"), "/pages/contact": shopify("Page not found")}))
    kept = saved()
    assert (kept["email"], kept["page_url"], kept["outcome"]) == (None, None, "nothing")
    assert kept["checked_at"] is not None and ran.sum["with_neither"] == 1


# ── an address nobody can write to ───────────────────────────────────────────────────────────────────────────

FORM = "<form><textarea></textarea></form>"


class Mail:
    """The lookup: the domains in `dead` cannot receive mail, those in `unknown` could not be looked up."""

    def __init__(self, *dead: str, unknown: Sequence[str] = ()) -> None:
        self.dead, self.unknown, self.asked = set(dead), set(unknown), []

    def __call__(self, domain: str):
        self.asked.append(domain)
        return None if domain in self.unknown else domain not in self.dead


def test_an_address_on_a_dead_domain_is_dropped_and_a_page_with_another_way_is_linked(refresh):
    net = Net({CONTACT_POLICY: shopify("hi@shop-aa.example"), REFUND_POLICY: shopify("Returns"), "/pages/contact": shopify(FORM)})
    ran = refresh(net, mail=Mail("shop-aa.example"))
    kept = saved()
    assert [kept[k] for k in ("email", "email_domain", "email_role", "email_page")] == [None] * 4
    assert kept["page_url"] == f"https://{A}/pages/contact" and kept["checked_at"] is not None
    assert on_db(contacts.contact_for, A)["page_url"] == f"https://{A}/pages/contact"
    assert (ran.code, ran.sum["saved"], ran.sum["with_email"], ran.sum["with_page"]) == (0, 1, 0, 1)
    assert (ran.sum["no_mail"], ran.sum["mail_unknown"]) == (1, 0) and "@" not in ran.text


def test_a_contact_page_that_shows_only_a_dead_address_is_still_linked(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}), mail=Mail(A))
    kept = saved()
    assert (kept["email"], kept["page_url"]) == (None, f"https://{A}{CONTACT_POLICY}")


@pytest.mark.parametrize("beside", ['<a href="tel:+15550100">Call</a>', FORM, "desk@parent.example"])
def test_a_page_with_a_dead_address_and_another_way_stays_the_page(refresh, beside):
    refresh(Net({CONTACT_POLICY: shopify(f"{HELP} {beside}"), "/pages/contact": shopify(FORM)}), mail=Mail(A))
    assert saved()["page_url"] == f"https://{A}{CONTACT_POLICY}"


def test_the_next_best_address_on_the_page_takes_its_place(refresh):
    ran = refresh(Net({CONTACT_POLICY: shopify(f"{HELP} shopa.desk@gmail.com")}), mail=Mail(A))
    kept = saved()
    assert (kept["email"], kept["email_domain"]) == ("shopa.desk@gmail.com", "free") and ran.sum["no_mail"] == 1


def test_a_sure_address_that_is_dead_does_not_end_the_reading(refresh):
    routes = {CONTACT_POLICY: shopify("nothing", 404), REFUND_POLICY: shopify("help@shop-a.example"),
              "/pages/contact": shopify("support@mail.shop-a.example")}
    alive, dead = Net(routes), Net(routes)
    refresh(alive)
    assert "/pages/contact" not in alive.pages() and saved()["email"] == HELP
    refresh(dead, "--domains", A, mail=Mail(A))
    assert "/pages/contact" in dead.pages()
    assert (saved()["email"], saved()["email_page"]) == ("support@mail.shop-a.example", "pages_contact")


def test_a_read_that_finds_the_saved_address_dead_removes_it(refresh):
    net = Net({CONTACT_POLICY: shopify(HELP), "/pages/contact": shopify(FORM)})
    refresh(net)
    assert saved()["email"] == HELP
    refresh(net, "--domains", A, mail=Mail(A))
    assert (saved()["email"], saved()["page_url"]) == (None, f"https://{A}/pages/contact")


def test_a_dead_address_from_a_read_that_broke_off_is_not_kept(refresh):
    ran = refresh(Net({CONTACT_POLICY: shopify(HELP), REFUND_POLICY: answer(503)}), mail=Mail(A))
    assert saved()["email"] is None and (ran.sum["kept"], ran.sum["no_mail"]) == (1, 1)


def test_a_lookup_that_fails_drops_nothing_and_is_counted(refresh):
    ran = refresh(Net({CONTACT_POLICY: shopify(HELP)}), mail=Mail(unknown=[A]))
    assert saved()["email"] == HELP
    assert (ran.sum["with_email"], ran.sum["no_mail"], ran.sum["mail_unknown"]) == (1, 0, 1)


@pytest.mark.parametrize("answer_", ["dead", "unknown", "alive"])
def test_a_domain_is_looked_up_once_a_run_whatever_came_back(refresh, answer_):
    mail = Mail(*(["gmail.com"] if answer_ == "dead" else []), unknown=["gmail.com"] if answer_ == "unknown" else [])
    net = Net({(host, path): shopify(f"{host[5]}@gmail.com") for host in (A, B, C) for path in (CONTACT_POLICY, REFUND_POLICY)})
    ran = refresh(net, directory=(A, B, C), mail=mail)
    assert mail.asked == ["gmail.com"]
    assert (ran.sum["with_email"], ran.sum["no_mail"], ran.sum["mail_unknown"]) == {
        "dead": (0, 3, 0), "unknown": (3, 0, 3), "alive": (3, 0, 0)}[answer_]


def test_only_an_address_that_would_be_saved_is_looked_up(refresh):
    mail = Mail()
    refresh(Net({CONTACT_POLICY: shopify(f"{HELP} jane@gmail.com help@affirm.com press@parent.example")}), mail=mail)
    assert mail.asked == [A]


def test_a_page_full_of_dead_domains_cannot_keep_the_job_busy(refresh):
    many = [f"help@dead-{n}.example" for n in range(40)]
    mail = Mail(*(a.partition("@")[2] for a in many))
    ran = refresh(Net({CONTACT_POLICY: shopify(" ".join(many))}), mail=mail)
    assert len(mail.asked) == job.NO_MAIL_STOP and ran.code == 0
    assert (saved()["email"], saved()["page_url"], ran.sum["no_mail"]) == (None, f"https://{A}{CONTACT_POLICY}", 1)


class _Server:
    def __init__(self, name: str) -> None:
        self.exchange = dns.name.from_text(name)


@pytest.mark.parametrize("answer_,receives", [
    ([_Server("mx1.mail.example.")], True), ([_Server("."), _Server("mx1.mail.example.")], True),
    ([_Server(".")], False),  # it says it takes no mail
    (dns.resolver.NXDOMAIN(), False),
    (dns.resolver.NoAnswer(), False),  # also when it has a web address: that is its shop platform's
    (dns.resolver.LifetimeTimeout(timeout=3, errors=[]), None), (dns.resolver.NoNameservers(), None), (dns.exception.DNSException(), None),
    (OSError("no network"), None)])
def test_what_a_lookup_says(monkeypatch, answer_, receives):
    asked = []

    class Resolver:
        def resolve(self, name, kind, **how):
            asked.append((name, kind, how))
            if isinstance(answer_, Exception):
                raise answer_
            return answer_

    monkeypatch.setattr(dns.resolver, "Resolver", Resolver)
    assert job.receives_mail("shop-a.example") is receives
    # The name is absolute, so the machine's own search list can never answer for it; and one lookup has 3 seconds.
    assert asked == [("shop-a.example.", "MX", {"lifetime": 3.0, "search": False})]


def test_a_machine_without_a_name_server_knows_nothing(monkeypatch):
    def none():
        raise dns.resolver.NoResolverConfiguration()

    monkeypatch.setattr(dns.resolver, "Resolver", none)
    assert job.receives_mail("shop-a.example") is None


def test_the_job_asks_the_real_lookup():
    import inspect

    assert inspect.signature(job.amain).parameters["mail"].default is job.receives_mail


def test_the_first_contact_page_that_helps_is_the_one_kept(refresh):
    refresh(Net({CONTACT_POLICY: shopify("Nothing here"), "/pages/contact": shopify("<form><textarea></textarea></form>"),
                 "/pages/contact-us": shopify('<a href="tel:+15550100">Call</a>')}))
    assert saved()["page_url"] == f"https://{A}/pages/contact"


def test_the_contact_policy_wins_when_the_two_policies_disagree(refresh):
    refresh(Net({CONTACT_POLICY: shopify("info@shop-a.example"), REFUND_POLICY: shopify("support@shop-a.example")}))
    kept = saved()
    assert (kept["email"], kept["email_page"]) == ("info@shop-a.example", "policy_contact")


def test_the_refund_policy_gives_an_email_but_is_never_the_contact_page(refresh):
    refresh(Net({CONTACT_POLICY: shopify("none", 404), REFUND_POLICY: shopify(HELP)}))
    kept = saved()
    assert (kept["email"], kept["email_page"], kept["page_url"]) == (HELP, "policy_refund", None)


def test_an_address_we_may_give_out_beats_a_better_named_one_we_may_not(refresh):
    refresh(Net({CONTACT_POLICY: shopify("shop.a.support@gmail.com"), REFUND_POLICY: shopify("info@shop-a.example")}))
    kept = saved()
    assert (kept["email"], kept["email_page"]) == ("info@shop-a.example", "policy_refund")


def test_an_address_too_long_for_the_table_is_passed_over(refresh):
    long = "support" * 8 + "@" + ".".join(["a" * 63] * 3) + f".{A}"
    [pick] = check.candidates([check.Email(long, "text")], A)
    assert len(long) > contacts.MAX_EMAIL_CHARS and job.is_sure(long, pick.dom, A)
    assert [e.address for e in check.read_page(long.encode()).emails] == [long]
    refresh(Net({CONTACT_POLICY: shopify(f"{long} hello@shop-a.example")}))
    assert saved()["email"] == "hello@shop-a.example"


def test_the_page_link_leaves_the_market_to_the_store(refresh):
    """The crawler was sent to a market subfolder of the www host; the buyer's own market is the store's to pick."""
    refresh(Net({CONTACT_POLICY: redirect(f"https://www.{A}/en-ca{CONTACT_POLICY}", x_shopid="1"),
                 (f"www.{A}", f"/en-ca{CONTACT_POLICY}"): shopify(HELP)}))
    assert saved()["page_url"] == f"https://www.{A}{CONTACT_POLICY}"


NEW = "shop-a.test"


def test_a_store_that_forwards_its_pages_keeps_its_own_link(refresh):
    """The buyer opens the store's own address, and the store sends them on."""
    refresh(Net({CONTACT_POLICY: redirect(f"https://{NEW}{CONTACT_POLICY}"), (NEW, CONTACT_POLICY): shopify(f"help@{NEW}")}))
    kept = saved()
    assert (kept["email"], kept["email_domain"], kept["page_url"]) == (f"help@{NEW}", "brand", f"https://{A}{CONTACT_POLICY}")
    assert on_db(contacts.contact_for, A)["page_url"] == f"https://{A}{CONTACT_POLICY}"


def test_a_store_that_sends_everyone_to_the_front_of_its_new_domain_gets_no_link(refresh):
    refresh(Net({CONTACT_POLICY: redirect(f"https://{NEW}/"), (NEW, CONTACT_POLICY): redirect(f"https://www.{NEW}{CONTACT_POLICY}"),
                 (f"www.{NEW}", CONTACT_POLICY): shopify(f"help@{NEW}")}))
    assert (saved()["email"], saved()["page_url"]) == (f"help@{NEW}", None)


@pytest.mark.parametrize("given,kept", [(answer(503), True), (httpx.ReadTimeout("slow"), True), (answer(404), False)])
def test_a_help_site_that_cannot_be_read_does_not_erase_the_contact(refresh, given, kept):
    helps = f"help.{A}"
    moved = {CONTACT_POLICY: shopify("none", 404), "/pages/contact": redirect(f"https://{helps}/hc")}
    refresh(Net({**moved, (helps, "/hc"): page(HELP)}))
    refresh(Net({**moved, (helps, "/hc"): given}), "--domains", A)
    assert (saved()["email"] == HELP) is kept


def test_a_link_opens_the_page_that_was_read(refresh):
    """The www host is the one that forwards this page, and the new domain is linked only where the store leads to it."""
    form, www = page("<form><textarea></textarea></form>"), f"www.{A}"
    front = dict.fromkeys((CONTACT_POLICY, "/pages/contact", "/contact", "/contact-us"), redirect(f"https://{www}/"))
    refresh(Net({**front, (www, "/contact"): redirect("/pages/help"), (www, "/pages/help"): form}))
    assert saved()["page_url"] == f"https://{www}/contact"
    refresh(Net({CONTACT_POLICY: redirect(f"https://{NEW}{CONTACT_POLICY}"), (NEW, CONTACT_POLICY): redirect(f"https://www.{NEW}/"),
                 (f"www.{NEW}", CONTACT_POLICY): form}), "--domains", A)
    assert saved()["page_url"] is None
    refresh(Net({CONTACT_POLICY: redirect(f"https://{NEW}{CONTACT_POLICY}"), (NEW, "/contact"): form}), "--domains", A)
    assert saved()["page_url"] is None


@pytest.mark.parametrize("second", [
    {CONTACT_POLICY: redirect(f"https://{NEW}/")},
    {"/contact-us": redirect("/pages/help"), "/pages/help": redirect("/pages/help/"), "/pages/help/": page("none")}])
def test_a_page_that_moves_does_not_erase_what_another_page_still_shows(refresh, second):
    refresh(Net({"/contact": page(HELP)}))
    refresh(Net({"/contact": page(HELP), **second}), "--domains", A)
    assert (saved()["email"], saved()["page_url"]) == (HELP, f"https://{A}/contact")


EVERY_PAGE = (CONTACT_POLICY, REFUND_POLICY, "/pages/contact", "/pages/contact-us", "/contact", "/contact-us")


@pytest.mark.parametrize("second", [
    {"/contact": redirect("/pages/help"), "/pages/help": redirect("/contact")},
    {"/contact": redirect(f"https://help.{A}/hc"), (f"help.{A}", "/hc"): redirect(f"https://{A}/contact")},
    dict.fromkeys(EVERY_PAGE, redirect(f"https://{NEW}/", status=302))])
def test_a_circle_or_a_front_page_elsewhere_does_not_erase_the_contact(refresh, second):
    refresh(Net({"/contact": page(HELP)}))
    refresh(Net(second), "--domains", A)
    assert (saved()["email"], saved()["page_url"], saved()["outcome"]) == (HELP, f"https://{A}/contact", "unread")


def test_a_help_site_one_hop_too_deep_does_not_erase_the_contact(refresh):
    helps = f"help.{A}"
    first = {"/contact": redirect(f"https://{helps}/hc"), (helps, "/hc"): redirect("/hc/en-us")}
    refresh(Net({**first, (helps, "/hc/en-us"): page(HELP)}))
    assert saved()["email"] == HELP
    refresh(Net({**first, (helps, "/hc/en-us"): redirect("/hc/en-us/"), (helps, "/hc/en-us/"): page(HELP)}), "--domains", A)
    assert saved()["email"] == HELP


def test_a_moved_contact_page_is_linked_by_the_address_the_store_forwards(refresh):
    helps = f"help.{A}"
    refresh(Net({CONTACT_POLICY: shopify("none", 404), "/pages/contact": redirect(f"https://{helps}/hc"),
                 (helps, "/hc"): page("<form><textarea></textarea></form>")}))
    assert saved()["page_url"] == f"https://{A}/pages/contact"


# ── reading again ───────────────────────────────────────────────────────────────────────────────────────────


def test_a_whole_read_that_no_longer_shows_the_address_removes_it(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    ran = refresh(Net({CONTACT_POLICY: shopify("gone", 404), REFUND_POLICY: shopify("gone", 404)}), "--domains", A)
    kept = saved()
    assert ran.sum["saved"] == 1
    assert (kept["email"], kept["email_domain"], kept["email_role"], kept["email_page"], kept["page_url"]) == (None,) * 5


@pytest.mark.parametrize("refused", [answer(429), answer(503), httpx.ReadTimeout("slow")])
def test_a_read_the_store_refused_keeps_what_was_found_before(refresh, refused):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    on_db(cases.age, A, 10, "checked_at", "tried_at")
    before = saved()
    ran = refresh(Net({CONTACT_POLICY: refused}), "--domains", A)
    after = saved()
    assert ran.sum["kept"] == 1 and ran.sum["saved"] == 0 and after["outcome"] == "unread"
    assert after["tried_at"] > before["tried_at"]
    assert {k: after[k] for k in after if k not in ("tried_at", "outcome")} == {
        k: before[k] for k in before if k not in ("tried_at", "outcome")}


def test_a_read_that_broke_off_after_an_email_keeps_the_email(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP), REFUND_POLICY: answer(503)}))
    kept = saved()
    assert (kept["email"], kept["outcome"]) == (HELP, "email") and kept["checked_at"] is not None


def test_a_read_that_broke_off_with_only_an_unsure_address_changes_nothing(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    refresh(Net({CONTACT_POLICY: shopify("ops@parent-company.example"), REFUND_POLICY: answer(503)}), "--domains", A)
    assert (saved()["email"], saved()["outcome"]) == (HELP, "unread")


def test_a_first_try_the_store_refused_leaves_a_row_with_no_contact(refresh):
    refresh(Net({CONTACT_POLICY: answer(403)}))
    kept = saved()
    assert (kept["email"], kept["page_url"], kept["checked_at"], kept["outcome"]) == (None, None, None, "unread")


def test_a_broken_off_read_does_not_replace_a_contact_with_a_lesser_one(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    before = saved()
    ran = refresh(Net({CONTACT_POLICY: answer(503), REFUND_POLICY: shopify("info@shop-a.example")}), "--domains", A)
    assert ran.sum["kept"] == 1 and saved()["email"] == before["email"] and saved()["page_url"] == before["page_url"]


LOOP = redirect(f"https://{A}{CONTACT_POLICY}", x_shopid="1")


def test_a_page_that_runs_in_circles_does_not_replace_a_better_contact(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    ran = refresh(Net({CONTACT_POLICY: LOOP, REFUND_POLICY: shopify("info@shop-a.example")}), "--domains", A)
    kept = saved()
    assert ran.sum["kept"] == 1 and (kept["email"], kept["page_url"]) == (HELP, f"https://{A}{CONTACT_POLICY}")


def test_a_page_that_runs_in_circles_does_not_hide_the_other_pages(refresh):
    refresh(Net({CONTACT_POLICY: LOOP, REFUND_POLICY: shopify("info@shop-a.example"),
                 "/pages/contact": shopify("<form><textarea></textarea></form>")}))
    assert saved()["email"] == "info@shop-a.example" and on_db(contacts.contact_for, A) is not None


def test_an_answer_that_is_no_page_does_not_erase_the_contact(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    no_page = answer(200, "{}", content_type="application/json", x_shopid="1")
    ran = refresh(Net(dict.fromkeys((CONTACT_POLICY, REFUND_POLICY, "/pages/contact", "/pages/contact-us"), no_page)), "--domains", A)
    assert ran.sum["kept"] == 1 and saved()["email"] == HELP


@pytest.mark.parametrize("days,kept", [(89, HELP), (91, "info@shop-a.example")])
def test_a_broken_off_read_replaces_only_a_contact_not_seen_for_long(refresh, days, kept):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    on_db(cases.age, A, days, "checked_at", "tried_at")
    refresh(Net({CONTACT_POLICY: LOOP, REFUND_POLICY: shopify("info@shop-a.example")}), "--domains", A)
    assert saved()["email"] == kept


def test_a_broken_off_read_that_saw_the_same_contact_makes_it_young(refresh):
    contact = contacts.Contact(**GOOD, page_url=f"https://{A}{CONTACT_POLICY}")
    on_db(contacts.save_read, A, contact, outcome="email")
    on_db(cases.age, A, 20, "checked_at")
    on_db(contacts.save_try, A, contacts.Contact(**GOOD))
    old = saved()["checked_at"]
    on_db(contacts.save_try, A, contact)
    assert saved()["checked_at"] > old and saved()["outcome"] == "unread"


def test_our_budget_ending_after_a_loop_is_not_recorded(refresh):
    row = {**check.empty_row(A, "unread"), "pages": {"policy_contact": check.CODE_LOOP, "policy_refund": check.CODE_BUDGET},
           "err": check.CODE_LOOP}
    assert check.cut_short(row) is True
    assert check.cut_short({**row, "pages": {"policy_contact": check.CODE_LOOP}}) is False


def test_a_store_our_own_budget_cut_off_is_not_recorded(refresh):
    ran = refresh(Net({CONTACT_POLICY: shopify("none")}), "--budget-seconds", "2")
    assert ran.code == 3 and saved() is None and (ran.sum["due"], ran.sum["left"]) == (1, 1)


def test_a_withheld_mark_outlives_every_read(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    on_db(database.execute, "UPDATE store_support_contacts SET withheld_at = '2026-01-01 00:00:00'")
    refresh(Net({CONTACT_POLICY: shopify(HELP)}), "--domains", A)
    refresh(Net({CONTACT_POLICY: answer(503)}), "--domains", A)
    assert saved()["withheld_at"] is not None and on_db(contacts.contact_for, A) is None


def test_failed_writes_in_a_row_end_the_run(monkeypatch, refresh, caplog):
    async def broken(*_a, **_k):
        raise RuntimeError(f"could not store {HELP}")

    monkeypatch.setattr(contacts, "save_read", broken)
    stores = [f"shop-{n}.example" for n in range(6)]
    net = Net({(s, CONTACT_POLICY): shopify(f"help@{s}") for s in stores})
    ran = refresh(net, directory=stores)
    assert ran.code == 3 and ran.sum["failed"] == job.SAVE_FAILURES_STOP == 3 and ran.sum["left"] == 3
    assert len({r.url.host for r in net.requests}) == 3
    assert '"stopped":"not_saved"' in ran.text and "@" not in caplog.text and "RuntimeError" in caplog.text


def test_failed_writes_that_are_not_in_a_row_do_not_end_the_run(monkeypatch, refresh):
    real, calls = contacts.save_read, []

    async def first_fails(*a, **k):
        calls.append(a)
        if len(calls) in (1, 3, 5):
            raise RuntimeError("blip")
        return await real(*a, **k)

    monkeypatch.setattr(contacts, "save_read", first_fails)
    stores = [f"shop-{n}.example" for n in range(6)]
    ran = refresh(Net({(s, CONTACT_POLICY): shopify(f"help@{s}") for s in stores}), directory=stores)
    assert ran.code == 3 and (ran.sum["failed"], ran.sum["saved"], ran.sum["left"]) == (3, 3, 0)


# ── which stores ────────────────────────────────────────────────────────────────────────────────────────────


def asked(net: Net) -> List[str]:
    return list(dict.fromkeys(r.url.host for r in net.requests))


def test_stores_with_an_order_go_first_and_no_store_twice(refresh):
    net = Net()
    ran = refresh(net, directory=(A, B, "not a host"), ordered=(f"WWW.{B}", C))
    assert asked(net) == [B, C, A] and ran.sum["due"] == 3


def test_the_limit_leaves_the_rest_due(refresh):
    net = Net()
    ran = refresh(net, "--limit", "1", directory=(A, B, C))
    assert asked(net) == [A] and (ran.sum["due"], ran.sum["left"]) == (3, 2)
    net = Net()
    refresh(net, "--limit", "1", directory=(A, B, C))
    assert asked(net) == [B]


def test_nothing_due_reads_nothing(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    net = Net()
    ran = refresh(net)
    assert net.requests == [] and ran.code == 0 and ran.sum["due"] == 0


def test_a_named_store_is_read_though_it_is_not_due(refresh):
    refresh(Net({CONTACT_POLICY: shopify(HELP)}))
    net = Net()
    refresh(net, "--domains", A, directory=(B,))
    assert asked(net) == [A]


@pytest.mark.parametrize("outcome,days,is_due", [("email", 89.9, False), ("email", 90.1, True), ("nothing", 89.9, False),
                                                 ("unread", 0.9, False), ("unread", 1.1, True)])
def test_when_a_store_is_due_again(outcome, days, is_due):
    assert (job.due([A], {A: contacts.Tried(outcome, days * 86400)}) == [A]) is is_due


def test_never_tried_first_then_longest_ago():
    tried = {A: contacts.Tried("email", 100 * 86400), B: contacts.Tried("unread", 140 * 86400)}
    assert job.due([A, B, None, C], tried) == [C, B, A]


def test_after_orders_reads_only_the_stores_somebody_just_bought_at(refresh):
    net = Net({CONTACT_POLICY: shopify(HELP)})
    ran = refresh(net, "--after-orders", directory=(B,), ordered=(C,), lately_ordered=(f"www.{A}",))
    assert asked(net) == [A] and ran.sum["due"] == 1 and saved()["email"] == HELP
    net = Net()
    ran = refresh(net, "--after-orders", directory=(B,), ordered=(C,), lately_ordered=(A,))  # the next order there
    assert net.requests == [] and (ran.code, ran.sum["due"]) == (0, 0)


def test_with_nothing_bought_no_store_is_asked(refresh):
    net = Net()
    ran = refresh(net, "--after-orders", directory=(A, B), ordered=(C,))
    assert net.requests == [] and (ran.code, ran.sum["due"]) == (0, 0)


def test_a_store_that_refused_is_tried_again_the_day_after(refresh):
    refresh(Net({CONTACT_POLICY: answer(429)}), "--after-orders", lately_ordered=(A,))
    assert saved()["outcome"] == contacts.UNREAD
    for days, stores in ((0.9, []), (0.2, [A])):
        on_db(cases.age, A, days, "tried_at")
        net = Net({CONTACT_POLICY: shopify(HELP)})
        refresh(net, "--after-orders", lately_ordered=(A,))
        assert asked(net) == stores
    assert saved()["email"] == HELP


def test_after_orders_takes_no_named_stores(refresh):
    net = Net()
    ran = refresh(net, "--after-orders", "--domains", A, lately_ordered=(A,))
    assert ran.code == 2 and net.requests == [] and "sources" in ran.text


def test_which_orders_count_as_lately():
    on_db(cases.check_lately, job)


def test_a_store_is_asked_again_long_before_its_contact_is_too_old():
    assert contacts.REFRESH_DAYS + job.ORDER_DAYS + job.RETRY_DAYS < contacts.SERVE_DAYS / 2


# ── the table's own rules ───────────────────────────────────────────────────────────────────────────────────


GOOD = {"email": HELP, "email_domain": "own", "email_role": "support", "email_page": "policy_contact"}


@pytest.mark.parametrize("change", [
    {"email_domain": "elsewhr"}, {"email_role": "boss"}, {"email_page": None}, {"email": None},
    {"email": "a" * 250 + "@b.example"}, {"page_url": f"http://{A}/contact"}, {"page_url": "https://elsewhere.example/contact"},
    {"page_url": f"https://{A}/contact?x=1"}, {"page_url": f"https://{A}/contact#x"}, {"page_url": f"https://{A}:444/contact"},
    {"page_url": f"https://u@{A}/contact"}, {"page_url": f"https://{A}/" + "a" * 320}, {"page_url": "https://[bad"}])
def test_the_writer_refuses_a_contact_that_is_not_whole_or_of_no_known_kind(change):
    with pytest.raises(ValueError):
        on_db(contacts.save_read, A, contacts.Contact(**{**GOOD, **change}), outcome="email")
    assert saved() is None


def test_a_try_is_never_saved_as_a_whole_read():
    with pytest.raises(ValueError):
        on_db(contacts.save_read, A, contacts.Contact(), outcome=contacts.UNREAD)


def test_what_a_reader_gets():
    on_db(contacts.save_read, f"WWW.{A}", contacts.Contact(**GOOD, page_url=f"https://www.{A}/contact"), outcome="email")
    got = on_db(contacts.contact_for, f"www.{A}")
    assert got.pop("checked_at")[-1] == "Z"
    assert got == {"email": HELP, "page_url": f"https://www.{A}/contact", "source": "store_page"}
    assert on_db(contacts.contact_for, B) is None


@pytest.mark.parametrize("contact,keys", [
    (contacts.Contact(**GOOD), {"email", "source", "checked_at"}),
    (contacts.Contact(page_url=f"https://{A}/contact"), {"page_url", "source", "checked_at"}), (contacts.Contact(), None)])
def test_an_absent_part_has_no_key(contact, keys):
    on_db(contacts.save_read, A, contact, outcome="email")
    got = on_db(contacts.contact_for, A)
    assert (got if got is None else set(got)) == keys


@pytest.mark.parametrize("days,served", [(364.9, True), (365.1, False)])
def test_a_contact_not_seen_for_a_year_is_not_given_out(days, served):
    on_db(contacts.save_read, A, contacts.Contact(**GOOD), outcome="email")
    on_db(cases.age, A, days, "checked_at")
    assert (on_db(contacts.contact_for, A) is not None) is served


def test_a_later_try_does_not_make_an_old_contact_young():
    on_db(contacts.save_read, A, contacts.Contact(**GOOD), outcome="email")
    on_db(cases.age, A, 366, "checked_at", "tried_at")
    on_db(contacts.save_try, A)
    assert on_db(contacts.contact_for, A) is None


def test_a_stored_link_to_another_host_is_not_given_out():
    on_db(contacts.save_read, A, contacts.Contact(page_url=f"https://{A}/contact"), outcome="form")
    on_db(database.execute, "UPDATE store_support_contacts SET page_url = 'https://elsewhere.example/contact'")
    assert on_db(contacts.contact_for, A) is None


@pytest.mark.parametrize("host", ["Shop-A.example", "www.shop-a.example", "WWW.Shop-A.Example", "wwwshop.example"])
def test_a_store_is_named_as_a_purchase_names_it(host):
    from routes.agent_commerce_reap import _merchant_domain_key

    assert contacts.fold(host) == _merchant_domain_key(host.lower())
