"""Private Accounts session, one durable reservation, only the enrollment API action."""
import asyncio
import hashlib
import re
import time
from types import SimpleNamespace

import httpx
import pytest
import jwt

from buyer_card_enrollment_app import app
from routes import buyer_card_enrollment as ep
from services.payment_orchestration import a2a_rail, purchase_consent

BUYER = 'internal-buyer-example'
EMAIL = 'buyer@example.test'
HOSTED = 'https://agent.agenzo.com/card?example=opaque'


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.setenv('PIVOTA_ENV', 'production')
    monkeypatch.setenv('BUYER_CARD_ENROLLMENT_ENABLED', 'true')
    monkeypatch.setenv('BUYER_CARD_ENROLLMENT_USER_SHA256', hashlib.sha256(BUYER.encode()).hexdigest())
    monkeypatch.setenv('BUYER_CARD_ENROLLMENT_UNTIL', str(int(time.time()) + 600))
    monkeypatch.setenv('AGENPAS_TERMS_URL', 'https://pivota.cc/terms')
    monkeypatch.setenv('AGENPAS_TERMS_VERSION', 'terms-v1')
    monkeypatch.setenv('AGENPAS_PRIVACY_URL', 'https://merchant.pivota.cc/privacy')
    monkeypatch.setenv('AGENPAS_PRIVACY_VERSION', 'privacy-v2')
    monkeypatch.setenv('BUYER_CARD_ENROLLMENT_OFFER_KEY', 'a-test-consent-offer-secret-0123456789abcdef')
    state = SimpleNamespace(calls=[], reservations=[], provider_url=HOSTED)

    state.user = {'id': BUYER, 'email': EMAIL, 'is_guest': False}

    async def account(token):
        return state.user

    monkeypatch.setattr(ep, '_account', account)

    async def reserve(buyer, cfg):
        if state.reservations:
            return False
        state.reservations.append((buyer, cfg.terms_version, cfg.privacy_version))
        return True

    class Client:
        def context_for(self, member, ref):
            return 'test-context-' + member

        async def send_action(self, **kwargs):
            state.calls.append(kwargs)
            card = a2a_rail.Card('payment.method-add-required-card', None,
                                 {'paymentMethodId': 'test-method', 'linkUrl': state.provider_url}, ())
            return a2a_rail.A2AResult(kind='cards', cards=[card], context_id=kwargs['context_id'])

    monkeypatch.setattr(ep, '_reserve', reserve)
    monkeypatch.setattr(ep, '_client', Client)
    return state


def browser(**changes):
    claims = {'aud': 'accounts', 'scope': 'accounts', 'membership_type': 'customer',
              'exp': int(time.time()) + 600, 'customer_user_id': BUYER}
    token = jwt.encode({**claims, **changes}, 'test-key-only-0123456789abcdefghijk', algorithm='HS256')
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ep.ACCOUNTS_ORIGIN,
                             cookies={ep.ACCESS_COOKIE_NAME: token}, follow_redirects=False)


async def review_form(client):
    seen = await client.get(ep.PATH)
    assert seen.status_code == 200
    assert 'Terms of Service' in seen.text and 'Privacy Policy' in seen.text and EMAIL in seen.text
    form = {k: re.search(f'name="{k}" value="([a-z0-9]+)"', seen.text)[1] for k in ('issued', 'offer')}
    return {**form, 'agree': 'yes'}


@pytest.mark.asyncio
async def test_single_enrollment(pilot):
    async with browser() as client:
        form = await review_form(client)
        assert not pilot.calls and not pilot.reservations
        response = await client.post(ep.PATH, data=form, headers={'Origin': ep.ACCOUNTS_ORIGIN})
        assert response.status_code == 303 and response.headers['Location'] == HOSTED
        assert not response.content and response.headers['Referrer-Policy'] == 'no-referrer'
        assert 'no-store' in response.headers['Cache-Control']
        again = await client.post(ep.PATH, data=form, headers={'Origin': ep.ACCOUNTS_ORIGIN})
        assert again.status_code == 409 and 'Location' not in again.headers
    assert pilot.reservations == [(hashlib.sha256(BUYER.encode()).hexdigest(), 'terms-v1', 'privacy-v2')]
    assert len(pilot.calls) == 1
    call = pilot.calls[0]
    assert (call['component'], call['action'], call['payload']) == ('payment.method-add', 'submit', {'user_email': EMAIL})
    assert BUYER not in call['member_id'] and EMAIL not in call['member_id']


@pytest.mark.parametrize('override', [{'is_guest': True}, {'id': 'different'}, {'email': ''}])
@pytest.mark.asyncio
async def test_verifies_buyer_identity(pilot, override):
    pilot.user.update(override)
    async with browser() as client:
        assert (await client.get(ep.PATH)).status_code == 404
        assert (await client.post(ep.PATH)).status_code == 404
    assert not pilot.calls


@pytest.mark.parametrize('environment', ['sandbox', 'staging', 'test', 'development', 'unexpected', ''])
@pytest.mark.asyncio
async def test_only_explicit_production_can_open_the_pilot(pilot, monkeypatch, environment):
    monkeypatch.setenv('PIVOTA_ENV', environment)
    monkeypatch.setenv('K_SERVICE', 'buyer-card-enrollment')

    def unexpected(*args, **kwargs):
        pytest.fail('A closed environment attempted an outbound request')

    for function in ('_account', '_reserve', '_client'):
        monkeypatch.setattr(ep, function, unexpected)
    async with browser() as client:
        assert (await client.get(ep.LANDING_PATH, headers={'Host': ep.LANDING_HOST})).status_code == 404
        assert (await client.get(ep.PATH)).status_code == 404
        assert (await client.post(ep.PATH)).status_code == 404


@pytest.mark.asyncio
async def test_gate_expiry_and_subject(monkeypatch, pilot):
    async with browser() as client:
        for env, value in [('BUYER_CARD_ENROLLMENT_USER_SHA256', ''), ('BUYER_CARD_ENROLLMENT_ENABLED', 'false'),
                           ('BUYER_CARD_ENROLLMENT_UNTIL', str(int(time.time()) - 1)),
                           ('BUYER_CARD_ENROLLMENT_UNTIL', str(int(time.time()) + 2 * 86400))]:
            with monkeypatch.context() as scope:
                scope.setenv(env, value)
                assert (await client.get(ep.PATH)).status_code == 404
    assert not pilot.calls


@pytest.mark.asyncio
async def test_consent_and_origin(pilot, monkeypatch):
    async with browser() as client:
        form = await review_form(client)
        for headers, submitted in [({'Origin': 'https://other.test'}, form), ({'Origin': 'null'}, form),
                ({'Origin': ep.ACCOUNTS_ORIGIN}, {**form, 'agree': ''}),
                ({'Origin': ep.ACCOUNTS_ORIGIN}, {**form, 'offer': '0' * 64}),
                ({'Origin': ep.ACCOUNTS_ORIGIN}, {**form, 'email': 'other@example.test'})]:
            assert (await client.post(ep.PATH, data=submitted, headers=headers)).status_code == 403
        monkeypatch.setenv('AGENPAS_TERMS_VERSION', 'new-terms')
        assert (await client.post(ep.PATH, data=form, headers={'Origin': ep.ACCOUNTS_ORIGIN})).status_code == 403
    assert not pilot.reservations and not pilot.calls


@pytest.mark.parametrize('url', ['https://agent-dev.agenzo.com/card', 'https://agent.agenzo.com@other.test/card',
                                'https://agent.agenzo.com\\@other.test/card', 'javascript:alert(1)'])
@pytest.mark.asyncio
async def test_rejects_page_and_doesnt_repeat(pilot, url):
    pilot.provider_url = url
    async with browser() as client:
        form = await review_form(client)
        headers = {'Origin': 'null', 'Sec-Fetch-Site': 'same-origin'}
        failed = await client.post(ep.PATH, data=form, headers=headers)
        assert failed.status_code == 502 and 'Location' not in failed.headers and url not in failed.text
        assert (await client.post(ep.PATH, data=form, headers=headers)).status_code == 409
    assert len(pilot.calls) == 1


def test_isolated_routes():
    assert {(r.path, tuple(r.methods)) for r in app.routes} == {
        (ep.LANDING_PATH, ('GET',)), (ep.PATH, ('GET',)), (ep.PATH, ('POST',))}


@pytest.mark.asyncio
async def test_landing_is_public_static_and_exact(pilot, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('Landing contacted an account, storage or provider')

    for func in ('_account', '_reserve', '_client'):
        monkeypatch.setattr(ep, func, unexpected)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='https://pay.agenpaz.com') as client:
        response = await client.get(ep.LANDING_PATH)
        assert response.status_code == 200
        assert response.text.count('href=') == 1
        assert f'href="{ep.REVIEW_URL}"' in response.text
        assert EMAIL not in response.text and BUYER not in response.text
        assert 'no-store' in response.headers['cache-control']
        assert (await client.get(ep.LANDING_PATH + '?user=unused')).status_code == 404
        assert (await client.get('/agenpas/%63ard-setup')).status_code == 404
        assert (await client.get(ep.LANDING_PATH, headers={
            'host': 'api.pivota.cc', 'x-forwarded-host': 'pay.agenpaz.com'})).status_code == 404
        assert (await client.post(ep.LANDING_PATH)).status_code == 405
        monkeypatch.setenv('BUYER_CARD_ENROLLMENT_ENABLED', 'false')
        assert (await client.get(ep.LANDING_PATH)).status_code == 404
        monkeypatch.setenv('BUYER_CARD_ENROLLMENT_ENABLED', 'true')
        monkeypatch.setenv('BUYER_CARD_ENROLLMENT_UNTIL', str(int(time.time()) - 1))
        assert (await client.get(ep.LANDING_PATH)).status_code == 404


@pytest.mark.asyncio
async def test_storage_generation_precondition_controls_concurrent_claims(monkeypatch):
    made = []
    real_client = httpx.AsyncClient

    async def gcs(request):
        assert request.method == 'POST' and request.url.host == 'storage.googleapis.com'
        assert request.url.path == '/upload/storage/v1/b/pivota-example/o'
        assert dict(request.url.params) == {'name': ep.CLAIM_OBJECT, 'uploadType': 'media', 'ifGenerationMatch': '0',
                                            'fields': 'name,bucket,generation'}
        assert request.headers['Authorization'] == 'Bearer test-token'
        assert EMAIL.encode() not in request.content and HOSTED.encode() not in request.content
        if made:
            return httpx.Response(412)
        made.append(request.content)
        return httpx.Response(200, json={'name': ep.CLAIM_OBJECT, 'bucket': 'pivota-example', 'generation': '1'})

    monkeypatch.setattr(ep, '_storage_token', lambda: 'test-token')
    monkeypatch.setenv('BUYER_CARD_ENROLLMENT_BUCKET', 'pivota-example')
    monkeypatch.setattr(ep.httpx, 'AsyncClient', lambda **kwargs: real_client(transport=httpx.MockTransport(gcs), **kwargs))
    cfg = purchase_consent.ConsentConfig('https://pivota.cc/terms', '1', 'https://pivota.cc/privacy', '2', b'test')
    digest = hashlib.sha256(BUYER.encode()).hexdigest()
    claims = await asyncio.gather(*(ep._reserve(digest, cfg) for _ in range(12)))
    assert sum(claims) == len(made) == 1


@pytest.mark.asyncio
async def test_issuer_receives_only_access_cookie_and_redirect_is_refused(monkeypatch):
    real_client = httpx.AsyncClient
    seen = []
    def issuer(request):
        seen.append(str(request.url))
        assert request.headers['Cookie'] == 'acc_access_token=one-test-cookie'
        assert 'Authorization' not in request.headers
        return httpx.Response(302, headers={'Location': 'https://another.invalid/'})
    monkeypatch.setattr(ep.httpx, 'AsyncClient', lambda **kwargs: real_client(transport=httpx.MockTransport(issuer), **kwargs))
    assert await ep._account('one-test-cookie') is None
    assert seen == ['https://api.pivota.cc/accounts/auth/me']


@pytest.mark.parametrize('claims', [{'scope': 'accounts_refresh'}, {'aud': 'other'}, {'membership_type': 'merchant'},
                                    {'customer_user_id': 'other-buyer'}, {'exp': None}])
@pytest.mark.asyncio
async def test_untrusted_cookie_shape_precheck_precedes_account_lookup(pilot, monkeypatch, claims):
    async def unexpected(_):
        pytest.fail('Should not forward this cookie to Accounts')
    monkeypatch.setattr(ep, '_account', unexpected)
    async with browser(**claims) as client:
        assert (await client.get(ep.PATH)).status_code == 404


@pytest.mark.asyncio
async def test_unknown_storage_write_never_issues_provider_request(pilot, monkeypatch):
    async def lost_response(*_):
        raise httpx.ReadTimeout('No ACK')
    monkeypatch.setattr(ep, '_reserve', lost_response)
    async with browser() as client:
        form = await review_form(client)
        assert (await client.post(ep.PATH, data=form, headers={'Origin': ep.ACCOUNTS_ORIGIN})).status_code == 503
    assert not pilot.calls
