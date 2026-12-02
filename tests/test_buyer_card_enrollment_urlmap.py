import copy

import pytest

from infra.gcp import buyer_card_enrollment_urlmap as route


def snapshot():
    return {'selfLink': route.MAP, 'fingerprint': 'first',
            'hostRules': [{'hosts': ['api.pivota.cc'], 'pathMatcher': 'pm-api'}],
            'pathMatchers': [{'name': 'other', 'defaultService': 'other-service'},
                             {'name': 'pm-api', 'defaultService': route.BACKENDS + 'pivota-bes-web'}]}


def test_apply_and_rollback_preserve_concurrent_changes():
    start = snapshot()
    added = route.patch(start, 'add')
    assert added['fingerprint'] == 'first'
    assert 'pathRules' not in start['pathMatchers'][1]
    assert added['pathMatchers'][1]['pathRules'] == [route.RULE]
    fresh = {**start, **added, 'fingerprint': 'new-fingerprint'}
    assert route.patch(fresh, 'add') is None
    unrelated = {'paths': ['/accounts/other'], 'service': 'another-service'}
    fresh['pathMatchers'][1]['pathRules'].append(unrelated)
    reverted = route.patch(fresh, 'remove')
    assert reverted['fingerprint'] == 'new-fingerprint'
    assert reverted['pathMatchers'][1]['pathRules'] == [unrelated]
    assert reverted['pathMatchers'][0] == start['pathMatchers'][0]
    assert route.patch({**start, **reverted}, 'remove') is None


def test_refuses_shared_matcher_or_unexpected_behavior():
    shared = snapshot()
    shared['hostRules'].append({'hosts': ['other.example'], 'pathMatcher': 'pm-api'})
    with pytest.raises(ValueError):
        route.patch(shared, 'add')
    for key, rule in [('routeRules', [{'priority': 1}]), ('pathRules', [{'paths': ['/accounts/*']}]),
                      ('pathRules', [{**copy.deepcopy(route.RULE), 'service': 'elsewhere'}])]:
        candidate = snapshot()
        candidate['pathMatchers'][1][key] = rule
        with pytest.raises(ValueError):
            route.patch(candidate, 'add')
