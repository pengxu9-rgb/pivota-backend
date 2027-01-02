"""Authenticated offers.resolve, with mock credentials and no supplier or database traffic."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from main import app
from routes import agent_auth, agent_shop_gateway as gw
from services import assertion_replay_guard as replay, issuing_agent_assertion as identity
from services import offers_partner_access as access, offers_partner_input as opi
from services.bound_issuing_assertion import body_sha256, sign_bound_issuing_agent_assertion

PATH = '/agent/shop/v1/invoke'
SERVICE = 'mock-service'
SECRET = 'test-only-assertion-secret'
A, B = 'agent_aaaaaaaa', 'agent_bbbbbbbb'
KEYS = {'mock-a': A, 'mock-b': B}
GTIN = {'gtin': '4006381333931'}
URL = {'product_url': 'https://shop.invalid/products/serum'}
CLIENT = TestClient(app)


def body(payload=GTIN, operation='offers.resolve'):
    return json.dumps({'operation': operation, 'payload': {'product': {}, **payload},
                       'metadata': {'agent_id': A}}).encode()


def headers(key=None, token=None):
    result = {'Content-Type': 'application/json'}
    if key:
        result['X-API-Key'] = key
    if token:
        result[access.HEADER] = token
    return result


def signed(raw, **overrides):
    claims = {'v': 2, 'kind': 'agent', 'sub': A, 'op': access.OP, 'ts': int(time.time()),
              'jti': 'fresh-mock-nonce-01', 'm': 'POST', 'p': PATH, 'rid': None, 'bh': body_sha256(raw)}
    return sign_bound_issuing_agent_assertion({**claims, **overrides}, SECRET)


@pytest.fixture(autouse=True)
def state(monkeypatch):
    monkeypatch.setenv('OFFERS_RESOLVE_PARTNER_INPUT', 'authenticated')
    monkeypatch.setenv('ISSUING_AGENT_ASSERTION_SECRET', SECRET)
    monkeypatch.setenv('SHOP_INVOKE_KEYLESS_MODE', 'off')
    observed = {'read': [], 'used': set(), 'active': {A, B}, 'store': 'redis'}

    async def resolve_direct(key):
        return KEYS.get(key)

    async def service(key):
        return key == SERVICE

    async def active(agent, excluded):
        return agent if agent in observed['active'] and agent not in excluded else None

    async def registered(issuer, client):
        return B if issuer == 'partner-issuer' and client == 'confidential' else None

    async def claim(nonce, ttl):
        assert ttl >= 120
        first = nonce not in observed['used']
        observed['used'].add(nonce)
        return first, observed['store']

    async def excluded(_db):
        observed['read'].append('exclusions')
        return set()

    async def resolve(_db, partner, **kwargs):
        observed['read'].append(partner.by)
        return opi.SubjectOutcome(status='resolved', product_id='p1', sku_id='34')

    async def core(payload, *args, **kwargs):
        observed['read'].append('core')
        return {'status': 'success', 'offers': [{'offer_id': 'positive'}]}

    monkeypatch.setattr(agent_auth, 'resolve_issuing_agent_id', resolve_direct)
    monkeypatch.setattr(agent_auth, '_is_service_caller', service)
    monkeypatch.setattr(identity, '_active_agent_id', active)
    monkeypatch.setattr(identity, 'agent_for_oauth_client', registered)
    monkeypatch.setattr(replay, 'claim', claim)
    monkeypatch.setattr(gw, 'get_excluded_merchant_ids', excluded)
    monkeypatch.setattr(opi, 'resolve_subject', resolve)
    monkeypatch.setattr(gw, '_handle_offers_resolve', core)
    return observed


@pytest.mark.parametrize('operation', ['offers.resolve', 'offers_resolve', 'offersResolve'])
@pytest.mark.parametrize('payload', [URL, GTIN, {'product': {'title': 'serum'}}])
def test_aliases_deny_anonymous_metadata_and_service_only_before_reads(state, operation, payload):
    for key in [None, SERVICE, 'unknown']:
        res = CLIENT.post(PATH, content=body(payload, operation), headers=headers(key))
        assert res.status_code == 403
    assert not state['read']


@pytest.mark.parametrize('payload,by', [(GTIN, 'gtin'), (URL, 'product_url')])
@pytest.mark.parametrize('key', list(KEYS))
def test_active_direct_agent_and_revocation(state, payload, by, key):
    res = CLIENT.post(PATH, content=body(payload), headers=headers(key))
    assert res.status_code == 200 and res.json()['subject_resolution']['by'] == by
    assert state['read'] == ['exclusions', by, 'core']
    state['read'].clear()
    state['active'].remove(KEYS[key])
    assert CLIENT.post(PATH, content=body(payload), headers=headers(key)).status_code == 403
    assert not state['read']


@pytest.mark.parametrize('claims', [{'sub': A}, {'sub': B},
                                     {'kind': 'oauth', 'iss': 'partner-issuer', 'cid': 'confidential'}])
def test_verified_partner_subject_single_use(state, claims):
    raw = body()
    h = {**headers(SERVICE, signed(raw, **claims)), 'Authorization': 'Bearer ' + SERVICE}
    assert CLIENT.post(PATH, content=raw, headers=h).status_code == 200
    assert state['read'] == ['exclusions', 'gtin', 'core']
    state['read'].clear()
    assert CLIENT.post(PATH, content=raw, headers=h).status_code == 403
    assert not state['read']


@pytest.mark.parametrize('claims', [{'sub': 'inactive'}, {'kind': 'oauth', 'iss': 'unknown', 'cid': 'public'},
                                     {'op': 'offers.resolve'}, {'p': '/another'}, {'ts': 1}, {'m': 'GET'}])
def test_wrong_scope_or_inactive_subject(state, claims):
    raw = body()
    assert CLIENT.post(PATH, content=raw, headers=headers(SERVICE, signed(raw, **claims))).status_code == 403
    assert not state['read']


def test_wrong_credentials_body_and_replay_outage(state):
    raw = body()
    token = signed(raw)
    for h in [headers('mock-b', token), headers(SERVICE, 'v1.invalid'),
              {**headers(SERVICE), 'X-Pivota-Issuing-Agent': token},
              {**headers(SERVICE, token), 'Authorization': 'Bearer mock-b'}]:
        assert CLIENT.post(PATH, content=raw, headers=h).status_code == 403
    assert CLIENT.post(PATH, content=raw + b' ', headers=headers(SERVICE, token)).status_code == 403
    state['store'] = 'local'
    assert CLIENT.post(PATH, content=raw, headers=headers(SERVICE, token)).status_code == 403
    assert not state['read']


def test_product_id_still_uses_core_without_partner_lookup(state):
    assert CLIENT.post(PATH, content=body({'product': {'product_id': 'p1'}}), headers=headers()).status_code == 200
    assert state['read'] == ['core']
