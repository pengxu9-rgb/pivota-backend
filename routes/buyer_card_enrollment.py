"""One production buyer's standalone hosted card-page pilot. No purchase or payment operations."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import google.auth
from google.auth.transport.requests import Request as AuthRequest
import httpx
import jwt
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from config.platform import is_sandbox
from services.payment_orchestration import a2a_rail, purchase_consent

router = APIRouter(include_in_schema=False)
PATH = '/accounts/buyer/v1/card-enrollment'
ACCOUNTS_ORIGIN = 'https://agent.pivota.cc'
LANDING_PATH = '/agenpas/card-setup'
LANDING_HOST = 'pay.agenpaz.com'
REVIEW_URL = ACCOUNTS_ORIGIN + '/api' + PATH
PROVIDER_ORIGIN = 'https://agent.agenzo.com'
ACTION = 'evonet_card_page_requested_v1'
ACCESS_COOKIE_NAME = 'acc_access_token'
ACCOUNT_LOOKUP = 'https://api.pivota.cc/accounts/auth/me'
CLAIM_OBJECT = 'evonet-card-display/v1/claim.json'
HEADERS = {
    'Cache-Control': 'private, no-store', 'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
    'Content-Security-Policy': f"default-src 'none'; form-action 'self' {PROVIDER_ORIGIN}; frame-ancestors 'none'; base-uri 'none'",
}
logger = logging.getLogger(__name__)


def _page(code: int, content: str) -> HTMLResponse:
    return HTMLResponse('<!doctype html><html lang="en"><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>AgenPaz · Add a card</title><main>' + content + '</main></html>',
                        status_code=code, headers=HEADERS)


async def _account(token: str):
    # The existing issuer validates its own session. No JWT signing key is available to this service.
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5.0) as client:
        reply = await client.get(ACCOUNT_LOOKUP, headers={'Cookie': f'{ACCESS_COOKIE_NAME}={token}'})
        if reply.status_code != 200:
            return None
        return reply.json().get('user')


def _active_subject():
    # The platform also treats unknown managed environments as production for safety
    # checks. Only an explicit production label can enable an outbound pilot.
    if is_sandbox() or os.getenv('PIVOTA_ENV') != 'production':
        return None
    expected = os.getenv('BUYER_CARD_ENROLLMENT_USER_SHA256', '')
    deadline = os.getenv('BUYER_CARD_ENROLLMENT_UNTIL', '')
    if (os.getenv('BUYER_CARD_ENROLLMENT_ENABLED', '').lower() != 'true'
            or not re.fullmatch(r'[0-9a-f]{64}', expected) or not re.fullmatch(r'[0-9]{10}', deadline)
            or not 0 < int(deadline) - time.time() <= 86400):
        return None
    return expected


@router.get(LANDING_PATH)
async def landing(request: Request):
    if (request.headers.getlist('host') != [LANDING_HOST] or request.url.query
            or request.scope.get('raw_path') != LANDING_PATH.encode('ascii') or not _active_subject()):
        return _page(404, 'Page unavailable.')
    return _page(200, '<h1>Add a card</h1>'
                 f'<a href="{REVIEW_URL}" rel="noreferrer">Continue to card setup</a>')


async def _identity(request: Request):
    expected = _active_subject()
    if not expected or request.url.query:
        return None
    token = request.cookies.get(ACCESS_COOKIE_NAME, '')
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,8192}', token):
        return None
    try:
        # Reject refresh, cross-application and other buyers' cookies before the first-party check.
        # These unverified claims can only *reject*. The issuer validates the identical cookie's
        # signature and expiry, loads the live account, and its response must independently match.
        claims = jwt.decode(token, options={'verify_signature': False})
        subject = claims.get('customer_user_id')
        if (claims.get('aud') != 'accounts' or claims.get('scope') != 'accounts'
                or claims.get('membership_type') != 'customer' or not isinstance(claims.get('exp'), (int, float))
                or not isinstance(subject, str) or not subject
                or not hmac.compare_digest(hashlib.sha256(subject.encode()).hexdigest(), expected)):
            return None
        user = await _account(token)
    except (jwt.InvalidTokenError, httpx.HTTPError, ValueError, AttributeError):
        return None
    if not isinstance(user, dict) or user.get('is_guest') is not False:
        return None
    buyer_id = user.get('id')
    if (not isinstance(buyer_id, str) or not buyer_id
            or not hmac.compare_digest(hashlib.sha256(buyer_id.encode()).hexdigest(), expected)):
        return None
    email = user.get('email')
    if not isinstance(email, str) or len(email) > 254 or not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+', email):
        return None
    return expected, email


def _legal_config():
    cfg = purchase_consent.ConsentConfig(
        os.getenv('AGENPAS_TERMS_URL', ''), os.getenv('AGENPAS_TERMS_VERSION', ''),
        os.getenv('AGENPAS_PRIVACY_URL', ''), os.getenv('AGENPAS_PRIVACY_VERSION', ''),
        os.getenv('BUYER_CARD_ENROLLMENT_OFFER_KEY', '').encode(),
    )
    try:
        trusted_links = all(purchase_consent.valid_legal_url(url) and urlsplit(url).hostname in
                            {'pivota.cc', 'merchant.pivota.cc'} for url in (cfg.terms_url, cfg.privacy_url))
    except ValueError:
        return None
    if (trusted_links and len(cfg.secret) >= 32 and purchase_consent.valid_version(cfg.terms_version)
            and purchase_consent.valid_version(cfg.privacy_version)):
        return cfg
    return None


def _offer(cfg, buyer_digest: str, email: str, issued: str) -> str:
    fields = [ACTION, buyer_digest, email, cfg.terms_url, cfg.terms_version, cfg.privacy_url, cfg.privacy_version, issued]
    return hmac.new(cfg.secret, json.dumps(fields, separators=(',', ':')).encode(), hashlib.sha256).hexdigest()


@router.get(PATH)
async def review(request: Request):
    buyer = await _identity(request)
    if not buyer:
        return _page(404, 'Page unavailable. Sign in to the designated Pivota buyer account.')
    cfg = _legal_config()
    if not cfg:
        return _page(503, 'Card setup is unavailable.')
    buyer_digest, email = buyer
    issued = str(int(time.time()))
    proof = _offer(cfg, buyer_digest, email, issued)
    return _page(200, '<h1>Open the Evonet card page</h1>'
                 '<p>Evonet will receive your Pivota account email, ' + html.escape(email) +
                 ', to create one card setup session. For this test, leave the card fields empty and close the page.</p>'
                 f'<form method="post"><input type="hidden" name="issued" value="{issued}">'
                 f'<input type="hidden" name="offer" value="{proof}">'
                 '<label><input type="checkbox" required name="agree" value="yes"> I agree to the '
                 f'<a href="{html.escape(cfg.terms_url, quote=True)}">Terms of Service</a> and '
                 f'<a href="{html.escape(cfg.privacy_url, quote=True)}">Privacy Policy</a>'
                 ' and authorize Pivota to share my account email with Evonet for this session.</label>'
                 '<p><button type="submit">Open Evonet card page</button></p></form>')


async def _accepted(request: Request, cfg, buyer_digest: str, email: str) -> bool:
    origin = request.headers.get('origin')
    site = request.headers.get('sec-fetch-site')
    if origin != ACCOUNTS_ORIGIN and not (origin == 'null' and site == 'same-origin'):
        return False
    if site and site != 'same-origin':
        return False
    if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
        return False
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 512:
            return False
        raw.extend(chunk)
    try:
        fields = parse_qs(raw.decode('ascii'), strict_parsing=True, max_num_fields=3)
    except ValueError:
        return False
    if set(fields) != {'agree', 'issued', 'offer'} or fields['agree'] != ['yes']:
        return False
    issued, proof = fields['issued'][0], fields['offer'][0]
    if not re.fullmatch(r'[0-9]{1,12}', issued) or not re.fullmatch(r'[a-f0-9]{64}', proof):
        return False
    age = int(time.time()) - int(issued)
    return 0 <= age <= 600 and hmac.compare_digest(_offer(cfg, buyer_digest, email, issued), proof)


def _storage_token():
    # Runtime service identity; the only storage grant is object creation on the one claim name.
    credential, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/devstorage.read_write'])
    credential.refresh(AuthRequest())
    return credential.token


async def _reserve(buyer_sha256: str, cfg) -> bool:
    # A committed claim is irreversible for this service. Even a timeout/replica restart cannot cause
    # a second provider call: only the winning, explicitly successful create may issue the request.
    bucket = os.getenv('BUYER_CARD_ENROLLMENT_BUCKET', '')
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', bucket):
        raise ValueError('Missing private reservation bucket.')
    token = await asyncio.to_thread(_storage_token)
    evidence = {'action': ACTION, 'buyer_sha256': buyer_sha256, 'terms_version': cfg.terms_version,
                'terms_url': cfg.terms_url, 'privacy_version': cfg.privacy_version, 'privacy_url': cfg.privacy_url,
                'accepted_at': datetime.now(timezone.utc).isoformat(), 'disclosure': 'account_email_to_evonet'}
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=8.0) as client:
        result = await client.post(f'https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o',
                                   params={'uploadType': 'media', 'name': CLAIM_OBJECT, 'ifGenerationMatch': '0',
                                           'fields': 'name,bucket,generation'},
                                   headers={'Authorization': 'Bearer ' + token}, json=evidence)
    if result.status_code == 412:
        return False
    if result.status_code != 200:
        raise RuntimeError('Reservation failed.')
    inserted = result.json()
    if (inserted.get('name') != CLAIM_OBJECT or inserted.get('bucket') != bucket
            or not re.fullmatch(r'[1-9][0-9]*', str(inserted.get('generation', '')))):
        raise RuntimeError('Reservation not acknowledged.')
    return True


def _client():
    if os.getenv(a2a_rail.A2A_RAIL_BASE_URL_ENV, '').rstrip('/') != PROVIDER_ORIGIN:
        raise a2a_rail.A2ARailConfigError('Production card page origin unavailable.')
    return a2a_rail.A2ARailClient(PROVIDER_ORIGIN, os.getenv(a2a_rail.A2A_RAIL_API_KEY_ENV, ''),
                                  timeout_s=8, total_timeout_s=15)


def _hosted_url(result, context):
    if not result.ok or result.context_id != context:
        return None
    card = result.card('payment.method-add-required-card') or result.card('payment.method-add-required')
    if card is None or not isinstance(card.data.get('paymentMethodId'), str) or not card.data['paymentMethodId']:
        return None
    url = card.data.get('linkUrl')
    if not isinstance(url, str) or not re.fullmatch(r'[!-~]{1,4096}', url) or '\\' in url:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.netloc == 'agent.agenzo.com' and parts.path.startswith('/'):
            return url
    except ValueError:
        pass
    return None


@router.post(PATH)
async def open_card_page(request: Request):
    buyer = await _identity(request)
    if not buyer:
        return _page(404, 'Page unavailable.')
    cfg = _legal_config()
    if not cfg:
        return _page(503, 'Card setup is unavailable.')
    buyer_digest, email = buyer
    if not await _accepted(request, cfg, buyer_digest, email):
        return _page(403, 'Reopen the review page and confirm the current terms.')
    try:
        client = _client()
        member = 'pvm_' + uuid.uuid4().hex[:24]
        context = client.context_for(member, 'buyer_card_page')
        if not await _reserve(buyer_digest, cfg):
            return _page(409, 'The one-time card setup request has already been used.')
    except Exception:
        logger.warning('buyer_card_enrollment preflight unavailable')
        return _page(503, 'Card setup is unavailable.')
    if _active_subject() != buyer_digest:
        return _page(410, 'The card-page pilot has ended.')
    try:
        result = await client.send_action(member_id=member, context_id=context, component='payment.method-add',
                                          action='submit', payload={'user_email': email})
        url = _hosted_url(result, context)
    except Exception:
        url = None
    if not url:
        return _page(502, 'The provider did not return a verified card page. The one-time request is closed.')
    return RedirectResponse(url=url, status_code=303, headers=HEADERS)
