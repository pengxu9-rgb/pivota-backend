"""Render a fingerprint-bound PATCH for the single production Accounts enrollment path."""
import argparse
import copy
import json
import sys

MAP = 'https://www.googleapis.com/compute/v1/projects/pivota-prod/global/urlMaps/pivota-urlmap'
BACKENDS = 'https://www.googleapis.com/compute/v1/projects/pivota-prod/global/backendServices/'
PATH = '/accounts/buyer/v1/card-enrollment'
RULE = {'paths': [PATH], 'service': BACKENDS + 'pivota-bes-buyer-card-enrollment'}


def patch(current, action):
    if current.get('selfLink') != MAP or not current.get('fingerprint'):
        raise ValueError('Expected an authenticated description of the current production URL map.')
    matchers = copy.deepcopy(current['pathMatchers'])
    hosts = [h for h in current['hostRules'] if h['pathMatcher'] == 'pm-api']
    api_hosts = [h for h in current['hostRules'] if 'api.pivota.cc' in h['hosts']]
    if len(hosts) != 1 or hosts != api_hosts or hosts[0]['hosts'] != ['api.pivota.cc']:
        raise ValueError('The API matcher must belong exclusively to api.pivota.cc.')
    matches = [m for m in matchers if m['name'] == 'pm-api']
    if len(matches) != 1 or matches[0].get('defaultService') != BACKENDS + 'pivota-bes-web':
        raise ValueError('The production API matcher or its default has changed.')
    api = matches[0]
    if api.get('routeRules'):
        raise ValueError('The API matcher uses advanced routing. Review its priorities explicitly.')
    rules = api.get('pathRules', [])
    existing = [r for r in rules if PATH in r.get('paths', [])]
    if existing and existing != [RULE]:
        raise ValueError('Another rule owns or modifies the pilot path.')
    if action == 'add':
        if existing:
            return None
        # An existing prefix might be an intentional separate security/ownership boundary.
        if any(PATH.startswith(p[:-1]) for rule in rules for p in rule['paths'] if p.endswith('/*')):
            raise ValueError('An existing prefix covers the pilot path. Check the owning service.')
        api['pathRules'] = [*rules, RULE]
    elif action == 'remove':
        if not existing:
            return None
        api['pathRules'] = [r for r in rules if r != RULE]
        if not api['pathRules']:
            del api['pathRules']
    else:
        raise ValueError('Expected add or remove.')
    return {'fingerprint': current['fingerprint'], 'pathMatchers': matchers}


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=['add', 'remove'])
    args = cli.parse_args()
    try:
        plan = patch(json.load(sys.stdin), args.action)
    except (ValueError, KeyError, TypeError) as exc:
        cli.exit(1, f'Cannot construct change: {exc}\n')
    if plan is None:
        cli.exit(3, 'Route already in the requested state. No PATCH to apply.\n')
    print(json.dumps(plan))
