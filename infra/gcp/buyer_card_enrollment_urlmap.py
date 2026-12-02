"""Render a fingerprint-bound PATCH for the Accounts path and optional AgenPaz landing."""
import argparse
import copy
import json
import sys

MAP = 'https://www.googleapis.com/compute/v1/projects/pivota-prod/global/urlMaps/pivota-urlmap'
BACKENDS = 'https://www.googleapis.com/compute/v1/projects/pivota-prod/global/backendServices/'
PATH = '/accounts/buyer/v1/card-enrollment'
RULE = {'paths': [PATH], 'service': BACKENDS + 'pivota-bes-buyer-card-enrollment'}
LANDING_RULE = {'paths': ['/agenpas/card-setup'], 'service': RULE['service']}


def _route(host_rules, matchers, action, host, name, default, rule):
    owners = [h for h in host_rules if h['pathMatcher'] == name]
    if (len(owners) != 1 or owners[0]['hosts'] != [host]
            or owners != [h for h in host_rules if host in h['hosts']]):
        raise ValueError(f'The {name} matcher must belong exclusively to {host}.')
    matches = [m for m in matchers if m['name'] == name]
    if len(matches) != 1 or matches[0].get('defaultService') != BACKENDS + default:
        raise ValueError(f'The {name} matcher or its default has changed.')
    matcher = matches[0]
    if matcher.get('routeRules'):
        raise ValueError(f'{name} uses advanced routing. Review its priorities explicitly.')
    path, = rule['paths']
    rules = matcher.get('pathRules', [])
    existing = [r for r in rules if path in r.get('paths', [])]
    if existing and existing != [rule]:
        raise ValueError(f'Another rule owns or modifies {path}.')
    if action == 'add':
        if existing:
            return
        # An existing prefix might be an intentional separate security/ownership boundary.
        if any(path.startswith(p[:-1]) for other in rules for p in other['paths'] if p.endswith('/*')):
            raise ValueError('An existing prefix covers the pilot path. Check the owning service.')
        matcher['pathRules'] = [*rules, copy.deepcopy(rule)]
    elif existing:
        matcher['pathRules'] = [r for r in rules if r != rule]
        if not matcher['pathRules']:
            del matcher['pathRules']


def patch(current, action, *, include_agenpaz=False):
    if current.get('selfLink') != MAP or not current.get('fingerprint'):
        raise ValueError('Expected an authenticated description of the current production URL map.')
    if action not in {'add', 'remove'}:
        raise ValueError('Expected add or remove.')
    matchers = copy.deepcopy(current['pathMatchers'])
    _route(current['hostRules'], matchers, action, 'api.pivota.cc', 'pm-api', 'pivota-bes-web', RULE)
    if include_agenpaz:
        _route(current['hostRules'], matchers, action, 'pay.agenpaz.com', 'pm-pay-agenpaz-com',
               'pivota-bes-gateway', LANDING_RULE)
    if matchers == current['pathMatchers']:
        return None
    return {'fingerprint': current['fingerprint'], 'pathMatchers': matchers}


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=['add', 'remove'])
    cli.add_argument('--include-agenpaz', action='store_true',
                     help='Also route the exact /agenpas/card-setup landing on pay.agenpaz.com.')
    args = cli.parse_args()
    try:
        plan = patch(json.load(sys.stdin), args.action, include_agenpaz=args.include_agenpaz)
    except (ValueError, KeyError, TypeError) as exc:
        cli.exit(1, f'Cannot construct change: {exc}\n')
    if plan is None:
        cli.exit(3, 'Route already in the requested state. No PATCH to apply.\n')
    print(json.dumps(plan))
