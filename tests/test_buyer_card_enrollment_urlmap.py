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


def with_landing():
    current = snapshot()
    current['hostRules'].append({'hosts': ['pay.agenpaz.com'], 'pathMatcher': 'pm-pay-agenpaz-com'})
    current['pathMatchers'].append({'name': 'pm-pay-agenpaz-com', 'defaultService': route.BACKENDS + 'pivota-bes-gateway'})
    return current


def test_add_remove_landing_and_api_independently_preserves_unrelated_routes():
    start = with_landing()
    api_only = {**start, **route.patch(start, 'add')}
    assert api_only['pathMatchers'][-1] == start['pathMatchers'][-1]
    added = route.patch(api_only, 'add', include_agenpaz=True)
    assert added['pathMatchers'][1]['pathRules'] == [route.RULE]
    assert added['pathMatchers'][-1]['pathRules'] == [route.LANDING_RULE]
    fresh = {**start, **added, 'fingerprint': 'later'}
    assert route.patch(fresh, 'add', include_agenpaz=True) is None
    unrelated = {'paths': ['/agenpas/other'], 'service': 'other'}
    fresh['pathMatchers'][-1]['pathRules'].append(unrelated)
    api_removed = route.patch(fresh, 'remove')
    assert api_removed['pathMatchers'][-1]['pathRules'] == [route.LANDING_RULE, unrelated]
    reverted = route.patch({**fresh, **api_removed}, 'remove', include_agenpaz=True)
    assert reverted['fingerprint'] == 'later'
    assert reverted['pathMatchers'][-1]['pathRules'] == [unrelated]
    assert reverted['pathMatchers'][:2] == start['pathMatchers'][:2]


@pytest.mark.parametrize('conflict', ['host', 'default', 'advanced', 'exact', 'prefix'])
def test_rejects_conflicting_landing_without_partial_changes(conflict):
    snapshot = with_landing()
    matcher = snapshot['pathMatchers'][-1]
    if conflict == 'host':
        snapshot['hostRules'][-1]['hosts'].append('other.example')
    elif conflict == 'default':
        matcher['defaultService'] = route.BACKENDS + 'other'
    elif conflict == 'advanced':
        matcher['routeRules'] = [{'priority': 123}]
    else:
        matcher['pathRules'] = [{'paths': ['/agenpas/card-setup' if conflict == 'exact' else '/agenpas/*'],
                                 'service': route.BACKENDS + 'other'}]
    before = copy.deepcopy(snapshot)
    with pytest.raises(ValueError):
        route.patch(snapshot, 'add', include_agenpaz=True)
    assert snapshot == before
