"""Interactive testing-only USD rehearsal. See reports/evonet_mc_agentpay_testing_runbook_2026_12_19.md.

No purchase row, scheduler, callback, persisted state or automatic retry. Only the
rail client handles credentials. Never print arguments, URLs, answers or errors.
"""
from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
import warnings
from contextlib import contextmanager
from urllib.parse import urlsplit

from services.payment_orchestration import a2a_rail as rail

TOKEN_ONLY = "token-only"
SETUP_CANCEL = "setup-and-cancel"
POLL = ("payment.await", "poll")
ADD_WAIT = "payment.method-add-await-card"


class Stop(Exception):
    """Fixed local reason only. Never construct this from a provider string."""


def require(ok, reason):
    if not ok:
        raise Stop(reason)


def private(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)  # never fall back to echo
        return getpass.getpass(prompt + " (hidden): ")


def confirm(prompt, word):
    require(private(f"{prompt} Type {word}") == word, "operator_stop")


@contextmanager
def stay_awake():
    """Prevent idle sleep during the rehearsal on battery or external power."""
    with subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, env={}) as guard:
        try:
            require(guard.poll() is None, "caffeinate_required")
            yield
        finally:
            if guard.poll() is None:
                guard.terminate()


def browser(url=None):
    # The operator supplies an empty tab in a regular Safari window. Evonet advises
    # against Private Browsing for Mastercard authentication. Only pass the link
    # through stdin, never the process list, clipboard, a file or a log.
    script = """
    const safari = Application('Safari');
    if (!safari.running()) throw Error('open Safari first');
    const tab = safari.windows[0].currentTab;
    if (tab.url() !== 'about:blank') throw Error('blank tab required');
    """
    if url is not None:
        script += "tab.url = " + json.dumps(url) + "; safari.activate();"
    result = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-"], input=script, text=True, timeout=12,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={},
    )
    require(result.returncode == 0, "blank_tab_required")


def check_url(url, host):
    require(isinstance(url, str) and url.isascii() and len(url) <= 4096
            and not re.search(r"[\x00-\x20\x7f\\]", url), "invalid_url")
    parts = urlsplit(url)
    require(parts.scheme == "https" and parts.netloc == host and parts.path.startswith("/"), "wrong_host")
    return parts


def checkout_input(cents):
    host = private("Approved test store hostname")
    require(re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}", host), "invalid_store")
    url = private("Approved test cart HTTPS URL")
    parts = check_url(url, host)
    require(parts.path.startswith(("/cart/", "/checkouts/")) and not parts.fragment, "invalid_cart")
    shipping = {key: private("Test shipping " + key)
                for key in (*rail.CHECKOUT_SHIPPING_REQUIRED, "state", "zip_code")}
    setup = rail.CheckoutSetup(
        checkout_url=url, shipping=shipping,
        cardholder_name=shipping["first_name"] + " " + shipping["last_name"],
        idempotency_key="usd-" + uuid.uuid4().hex, ceiling_minor=cents, currency="USD",
    )
    require(rail.checkout_setup_problem(setup) is None, "invalid_checkout_inputs")
    return setup


def single(result, context, *components):
    if not result.ok:
        print("Response", rail.rehearsal_response_summary(result), flush=True)
        raise Stop("response_not_ok")
    require(result.task_state in ("completed", "input-required"), "unexpected_task_state")
    require(result.context_id == context, "context_mismatch")
    require(len(result.cards) == 1, "unexpected_card_count")
    require(not result.card_codes_scrubbed, "card_code_scrubbed")
    card = result.cards[0]
    require(card.component in components, "unexpected_component")
    if result.credential_fields_stripped:
        require(card.component == "payment.method-list" and isinstance(result, rail.ReceiptOnlyMethodList),
                "credential_fields_stripped")
        print("Discarded payment.method-list upstream_card_info", flush=True)
    return card


def matching_method(data, method):
    rows = data.get("methods")
    require(isinstance(rows, list), "missing_method_list")
    matches = [row for row in rows if isinstance(row, dict) and row.get("id") == method]
    require(len(matches) == 1 and matches[0].get("status") == "ACTIVE"
            and matches[0].get("payment_brand") == "mastercard", "method_mismatch")


class Rehearsal:
    def __init__(self, client, member, cents, setup):
        self.client = client
        self.member = member
        self.cents = cents
        self.setup = setup
        self.host = client.testing_host
        self.enroll = client.fresh_context(member, "add")
        self.pay = client.fresh_context(member, "usd")
        self.checkout = client.fresh_context(member, "cart")
        self.stage = "preflight"

    async def send(self, context, pair, *expected, payload=None):
        result = await self.client.send_action(member_id=self.member, context_id=context,
                                               component=pair[0], action=pair[1], payload=payload or {})
        card = single(result, context, *expected)
        print("Observed", card.component, flush=True)  # matched to a fixed name
        return card.data

    async def bind(self):
        self.stage = "enrollment"
        deadline = time.monotonic() + 900
        page = await self.send(self.enroll, ("payment.method-add", "submit"), "payment.method-add-required-card",
                               payload={"brand": "mastercard_agentpay"})
        method = page.get("paymentMethodId")
        require(isinstance(method, str) and method, "missing_method_id")
        check_url(page.get("linkUrl"), self.host)
        browser(page["linkUrl"])
        confirm("Complete US card enrollment on the hosted page. Prepare a fresh about:blank tab in regular Safari.", "BOUND")
        require(time.monotonic() < deadline, "enrollment_timeout")
        data = await self.send(self.enroll, ("payment.method-add-required-card", "bound"), ADD_WAIT)
        while data.get("status") == "PENDING":
            require(data.get("paymentMethodId", method) == method, "enrollment_mismatch")
            require(time.monotonic() + 5 < deadline, "enrollment_timeout")
            await asyncio.sleep(5)
            data = await self.send(self.enroll, (ADD_WAIT, "poll"), ADD_WAIT)
        require(data.get("paymentMethodId", method) == method, "enrollment_mismatch")
        require(data.get("status") == "ACTIVE" and time.monotonic() < deadline, "enrollment_inactive")
        self.stage = "method_view"
        listing = await self.send(self.enroll, ("payment.method-view", "submit"), "payment.method-list",
                                  payload={"list_statuses": "ACTIVE"})
        matching_method(listing, method)
        print("PASS enrollment and ACTIVE method match", flush=True)
        return method

    async def request_page(self, method):
        self.stage = "token_setup"
        browser()  # check the blank tab before minting
        started = time.monotonic()
        result = await self.client.send_action(
            member_id=self.member, context_id=self.pay, component="payment.token-setup", action="submit",
            payload={"amount_cents": self.cents, "external_transaction_id": "usd_" + uuid.uuid4().hex,
                     "payment_method_id": method, "dynamic_data_type": "DTVC", "currency": "USD"})
        card = single(result, self.pay, "payment.method-list", rail.MC_PAID[0])
        if card.component == "payment.method-list":
            matching_method(card.data, method)
            self.stage = "method_select"
            page = await self.send(self.pay, ("payment.method-list", "select-method"), rail.MC_PAID[0],
                                   payload={"id": method, "payment_brand": "mastercard", "dynamic_data_type": "DTVC"})
        else:
            page = card.data
        issued = time.monotonic()
        token = page.get("paymentTokenId")
        require(isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", token)
                and page.get("status", "PENDING") == "PENDING", "invalid_page")
        check_url(page.get("authenticationUrl"), self.host)
        print("PASS payment.mc-action-required host and token ID. Expiry field present:",
              any(k.lower().endswith("expiresin") for k in page), flush=True)
        return started, issued, token, page["authenticationUrl"]

    async def credential_step(self, pair, token):
        # The poll can carry the only credential. In setup mode the existing
        # relay must handle it in the same call, without saving it or replaying.
        args = dict(member_id=self.member, context_id=self.pay, component=pair[0], action=pair[1])
        if self.setup is None:
            return rail.TokenRelay(token=await self.client.send_action(**args))
        return await self.client.relay_token_to_checkout(
            **args, expected_token_id=token, expected_marker="DTVC", checkout_context_id=self.checkout,
            setup=self.setup)

    async def wait_for_approval(self, started, issued, token, url):
        self.stage = "first_paid"
        print("Check the USD amount now. Wait for the prompt before clicking Pay or Continue.", flush=True)
        browser(url)
        await asyncio.sleep(max(0, issued + 30 - time.monotonic()))
        require(time.monotonic() < issued + 60, "first_paid_late")
        data = await self.send(self.pay, rail.MC_PAID, "payment.await")
        require(data == {"status": "PENDING"}, "expected_pending")
        print("PASS first paid at 30 to under 60 seconds returned PENDING await.", flush=True)
        self.stage = "approval"
        # Require a PENDING observation at or after 60 s, even after a slow first paid.
        while True:
            await asyncio.sleep(5)
            require(time.monotonic() < started + 570, "continue_timeout")
            data = await self.send(self.pay, POLL, "payment.await")
            require(data == {"status": "PENDING"}, "unexpected_early_approval")
            if time.monotonic() >= issued + 60:
                break
        require(time.monotonic() < started + 570, "continue_timeout")
        print("PASS PENDING through at least 60 seconds.", flush=True)
        confirm("If the USD amount matches, click Pay or Continue now and immediately acknowledge.", "CONTINUED")
        now = time.monotonic()
        require(now < started + 570, "continue_timeout")
        deadline = min(started + 900, now + 300)  # immediate Continue acknowledgment, never page issue
        self.client.acknowledge_continue(self.pay, deadline)
        print("Complete Mastercard authentication on the hosted page now.", flush=True)
        while time.monotonic() + 5 < deadline:
            await asyncio.sleep(5)
            require(time.monotonic() < deadline, "approval_timeout")
            relay = await self.credential_step(POLL, token)
            if self.client.validated:
                # The client checked the deadline before accepting the token.
                # An already matched setup still needs cancellation if its response was slow.
                return relay, "poll"
            require(time.monotonic() < deadline, "approval_timeout")
            data = single(relay.token, self.pay, "payment.await").data
            print("Observed payment.await", flush=True)
            if data == {"status": "ACTIVE"}:
                print("PASS delayed status-only ACTIVE", flush=True)
                self.stage = "post_active_fetch"
                return await self.credential_step(rail.MC_PAID, token), "post_active_paid"
            require(data == {"status": "PENDING"}, "unexpected_await")
        raise Stop("approval_timeout")

    async def run(self):
        method = await self.bind()
        started, issued, token, url = await self.request_page(method)
        relay, source = await self.wait_for_approval(started, issued, token, url)
        require(self.client.validated, "credential_refused")
        if self.setup is None:
            print(f"PASS matching ACTIVE payment.token-result and Mastercard DTVC shape. source={source} Checkout unobserved.")
            return
        # Cancel before evaluating the merchant/shipping echoes. Even malformed
        # echoes must not strand a checkout that the client safely identified.
        self.stage = "setup"
        require(self.client.can_cancel, "setup_unmatched")
        self.stage = "cancel"
        result = await self.client.send_action(member_id=self.member, context_id=self.checkout,
                                               component="checkout.confirm", action="cancel", payload={})
        counts = self.client.checkout_counts
        print("Checkout actions: setup=%d cancel=%d confirm=%d" % counts, flush=True)
        require(counts == (1, 1, 0) and result.context_id == self.checkout
                and result.http_status == 200 and result.kind == "unexpected_text"
                and result.text_parts and result.task_state == "completed" and not result.credential_fields_stripped,
                "cancel_unresolved")
        self.stage = "setup_echo"
        require(relay.checkout is not None, "setup_missing")
        card = single(relay.checkout, self.checkout, "checkout.confirm")
        require("cancel" in card.action_ids() and not relay.checkout.text_amounts_refused
                and card.data.get("merchant") == urlsplit(self.setup.checkout_url).hostname
                and isinstance(card.data.get("cardBrand"), str) and card.data["cardBrand"].lower() == "mastercard"
                and card.data.get("shipping") == rail.checkout_shipping(self.setup.shipping)
                and not card.data.get("errors") and not card.data.get("missing_required"), "checkout_mismatch")
        print(f"PASS matching ACTIVE payment.token-result and Mastercard DTVC shape. source={source}")
        print("PASS setup=%d cancel=%d confirm=%d with a completed text-only cancel reply." % counts)


def main():
    if sys.argv[1:] not in ([TOKEN_ONLY], [SETUP_CANCEL], ["--check-browser"]):
        print("Usage: python -m scripts.ops.a2a_mc_agentpay_usd_rehearsal {token-only|setup-and-cancel|--check-browser}")
        return 0 if sys.argv[1:] == ["--help"] else 2
    with_setup = sys.argv[1] == SETUP_CANCEL
    run = None
    try:
        if sys.argv[1:] == ["--check-browser"]:
            browser()
            print("PASS Safari blank tab only. Verify it is a regular window, not Private Browsing.")
            return 0
        require(sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty(), "private_terminal_required")
        confirm("Verify US test card, no workers/callbacks, capture and autofill off and an about:blank"
                " tab in regular Safari, not Private Browsing. For checkout verify the approved test store.", "ISOLATED")
        if with_setup:
            confirm("Verify a prior token-only PASS.", "TOKEN-PASS")
        browser()
        client = rail.SandboxMCClient(os.getenv(rail.A2A_RAIL_BASE_URL_ENV, ""),
                                      private("Testing API key"), with_setup=with_setup)
        amount = private("Approved USD ceiling in cents")
        require(re.fullmatch("[1-9][0-9]*", amount), "invalid_amount")
        cents = int(amount)
        setup = checkout_input(cents) if with_setup else None
        run = Rehearsal(client, "mc_test_" + uuid.uuid4().hex, cents, setup)
        confirm("Start a fresh testing run in " + sys.argv[1] + " mode?", "START")
        with stay_awake():
            asyncio.run(run.run())
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        if sys.argv[1:] == ["--check-browser"]:
            print("STOP browser check. Open an about:blank tab in regular Safari and verify Automation access.")
            return 1
        reason = str(exc) if isinstance(exc, Stop) else "interrupted_or_refused"
        print("STOP", run.stage if run else "preflight", reason, "Do not retry an uncertain action.")
        return 1


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    sys.exit(main())
