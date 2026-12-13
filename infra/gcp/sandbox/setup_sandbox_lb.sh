#!/usr/bin/env bash
# The sandbox's own global HTTPS load balancer: two hostnames, three Cloud Run services.
#
#   infra/gcp/sandbox/setup_sandbox_lb.sh            # dry run
#   APPLY=1 infra/gcp/sandbox/setup_sandbox_lb.sh    # controller + owner go (RUNBOOK.md step 7)
#   infra/gcp/sandbox/setup_sandbox_lb.sh dns        # print the DNS rounds (read-only)
#
#   $GATEWAY_HOST (sandbox.mcp.pivota.cc)  -> Cloud Run `gateway`
#     /_provision/*                        -> Cloud Run `provision`, behind Cloud Armor policy
#                                             sandbox-provision-allow: only PROVISION_ALLOWED_SOURCE_RANGES
#                                             (production's egress NAT address, config.local.sh) is allowed,
#                                             every other source gets 403. Nothing else routes to provision.
#   $AGENPAZ_HOST (sandbox.agenpaz.com)    -> Cloud Run `agenpaz` (the AgenPaz page; exclusive host)
#
# ORDER for provision: its backend service gets the policy (default rule deny 403 first, then the allow rule)
# BEFORE the URL map routes /_provision/* to it, so the path is never public without the allowlist. This script
# never deletes a rule or a policy: a rule it did not make stops the run and is named.
#
# Its own IP and its own URL map, in pivota-sandbox. It shares nothing with prod's pivota-urlmap,
# so a mistake here cannot route a prod hostname, and a prod mistake cannot route a sandbox one.
#
# The URL map's DEFAULT is a redirect to the gateway host, not a backend. In prod the default is
# the backend service, and that is how an early A record for an AgenPaz host once served the prod
# backend under that name (memory: verify-dns-after-each-round). Here an unknown Host header can
# only ever get a 301. The cert map has no catch-all either, so an unknown name fails TLS first.
#
# DNS ORDER (the rule from the AgenPaz host setup): certificates validate by DNS CNAME, so they go
# ACTIVE before any traffic record exists. Round 1 = the two _acme-challenge CNAMEs ONLY, no A/AAAA.
# Round 2 = the A records, only after RUNBOOK.md step 12 (the check through the LB) passes.
set -euo pipefail
# shellcheck source=infra/gcp/sandbox/config.sh
. "$(cd "$(dirname "$0")" && pwd)/config.sh"
PREFIX=sandbox
MODE="${1:-build}"

slug(){ printf '%s' "$1" | tr '.' '-'; }

print_dns(){
  local ip
  ip=$(g compute addresses describe "$PREFIX-lb-ip" --global --format='value(address)' 2>/dev/null || echo '<LB_IP>')
  say "DNS round 1 - certificate validation ONLY (no A/AAAA records yet)"
  for h in "$GATEWAY_HOST" "$AGENPAZ_HOST"; do
    g certificate-manager dns-authorizations describe "auth-$(slug "$h")" \
      --format="value[separator='  '](dnsResourceRecord.name,dnsResourceRecord.type,dnsResourceRecord.data)" 2>/dev/null \
      | sed 's/^/   /' || echo "   _acme-challenge.$h  CNAME  <shown after APPLY=1>"
  done
  say "DNS round 2 - ONLY after RUNBOOK.md step 12 passes (checked through the LB, certs ACTIVE)"
  echo "   $GATEWAY_HOST  A  $ip"
  echo "   $AGENPAZ_HOST  A  $ip"
  echo "   (no AAAA: the LB has an IPv4 address only)"
}
if [ "$MODE" = dns ]; then print_dns; exit 0; fi
[ "$MODE" = build ] || { echo "usage: $0 [dns]" >&2; exit 2; }

# The provision allowlist, refused before anything is made (config.sh has checked each range already: public,
# /24 to /32, on its own boundary, at most 5, no overlap).
[ -n "$PROVISION_ALLOWED_SOURCE_RANGES" ] || {
  printf 'refusing: PROVISION_ALLOWED_SOURCE_RANGES is empty in %s; it must be production'"'"'s egress address (rollout step 3), as a /32\n' "$SANDBOX_LOCAL_CONFIG" >&2
  exit 2; }
ARMOR="$PREFIX-provision-allow"
ARMOR_ALLOW_PRIORITY=1000
ARMOR_DEFAULT_PRIORITY=2147483647
# One inIpRange per range, joined by ||: the exact expression verify_checks.py's provision-armor check reads back.
ARMOR_EXPR=""
IFS=, read -r -a _ranges <<<"$PROVISION_ALLOWED_SOURCE_RANGES"
for _r in "${_ranges[@]}"; do
  ARMOR_EXPR="${ARMOR_EXPR:+$ARMOR_EXPR || }inIpRange(origin.ip, '$_r')"
done
unset _ranges _r

say "sandbox LB in $SANDBOX_PROJECT"; mode_banner

say "static anycast IP"
have g compute addresses describe "$PREFIX-lb-ip" --global \
  || run g compute addresses create "$PREFIX-lb-ip" --global --ip-version=IPV4 \
       --description="partner sandbox HTTPS LB"

say "serverless NEGs + backend services"
for svc in gateway agenpaz provision; do
  have g compute network-endpoint-groups describe "$PREFIX-neg-$svc" --region "$REGION" \
    || run g compute network-endpoint-groups create "$PREFIX-neg-$svc" \
         --region "$REGION" --network-endpoint-type=serverless --cloud-run-service="$svc"
  # No --protocol: a portName makes a backend service refuse a serverless NEG (setup_load_balancer.sh).
  # No --timeout either: add-backend then refuses the serverless NEG ("Timeout sec is not supported
  # for a backend service with Serverless network endpoint groups", step 6 on 2026-12-02). The
  # request timeout is Cloud Run's own, set on each service at deploy.
  have g compute backend-services describe "$PREFIX-bes-$svc" --global \
    || run g compute backend-services create "$PREFIX-bes-$svc" --global \
         --load-balancing-scheme=EXTERNAL_MANAGED --enable-logging --logging-sample-rate=1.0
  # A backend service left by a run that still passed --timeout cannot take the NEG. Stop and name
  # the one delete; this script never deletes. 30 is the API's own default when none is passed.
  bes_timeout=$(g compute backend-services describe "$PREFIX-bes-$svc" --global --format='value(timeoutSec)' 2>/dev/null || true)
  bes_backend=$(g compute backend-services describe "$PREFIX-bes-$svc" --global --format='value(backends[0].group)' 2>/dev/null || true)
  if [ -z "$bes_backend" ] && [ -n "$bes_timeout" ] && [ "$bes_timeout" != 30 ]; then
    echo "refusing: $PREFIX-bes-$svc exists with timeoutSec=$bes_timeout and no backend; a serverless NEG cannot be added to it." >&2
    echo "  delete it (its own go), then rerun this script:" >&2
    echo "  $GCLOUD --project $SANDBOX_PROJECT compute backend-services delete $PREFIX-bes-$svc --global --quiet" >&2
    exit 1
  fi
  if [ -z "$bes_backend" ]; then
    run g compute backend-services add-backend "$PREFIX-bes-$svc" --global \
      --network-endpoint-group="$PREFIX-neg-$svc" --network-endpoint-group-region="$REGION"
  fi
done

say "certificates (DNS-authorized: they issue before any A record exists)"
have g certificate-manager maps describe "$PREFIX-certmap" || run g certificate-manager maps create "$PREFIX-certmap"
for h in "$GATEWAY_HOST" "$AGENPAZ_HOST"; do
  s=$(slug "$h")
  have g certificate-manager dns-authorizations describe "auth-$s" \
    || run g certificate-manager dns-authorizations create "auth-$s" --domain="$h"
  have g certificate-manager certificates describe "cert-$s" \
    || run g certificate-manager certificates create "cert-$s" --domains="$h" --dns-authorizations="auth-$s"
  have g certificate-manager maps entries describe "entry-$s" --map="$PREFIX-certmap" \
    || run g certificate-manager maps entries create "entry-$s" --map="$PREFIX-certmap" \
         --hostname="$h" --certificates="cert-$s"
done

say "Cloud Armor $ARMOR on $PREFIX-bes-provision: allow $PROVISION_ALLOWED_SOURCE_RANGES, deny everything else (403)"
have g compute security-policies describe "$ARMOR" \
  || run g compute security-policies create "$ARMOR" --type=CLOUD_ARMOR \
       --description="sandbox provision: only production's egress may call /_provision/*"
# Only the two rules this script makes may exist. Another one (made by hand, or left from an older run) stops the
# run; it is named and never deleted here. Some gcloud releases print the described policy as a ONE-element list:
# that is read as the policy; an empty or longer list is unreadable.
armor_json=$(g compute security-policies describe "$ARMOR" --format=json 2>/dev/null) || armor_json=""
rules=$(printf '%s' "$armor_json" | python3 -I -c '
import json, sys
try:
    d = json.load(sys.stdin)
    if isinstance(d, list):
        assert len(d) == 1
        d = d[0]
    assert isinstance(d, dict)
    ps = [r["priority"] for r in d.get("rules") or []]
    assert all(isinstance(p, (int, str)) and str(p).isdigit() for p in ps)
except Exception:
    print("unreadable"); sys.exit(0)
print(" ".join(str(int(p)) for p in ps))')
if [ "$rules" = unreadable ]; then
  if [ "$APPLY" = 1 ]; then echo "refusing: could not read $ARMOR's rules" >&2; exit 1; fi
  echo "  [dry-run] $ARMOR does not exist yet; it would hold exactly rules $ARMOR_ALLOW_PRIORITY and the default"
else
  for pr in $rules; do
    case "$pr" in "$ARMOR_ALLOW_PRIORITY"|"$ARMOR_DEFAULT_PRIORITY") ;; *)
      echo "refusing: $ARMOR has a rule at priority $pr that this script did not make. Read it, then remove it (its own go):" >&2
      echo "  $GCLOUD --project $SANDBOX_PROJECT compute security-policies rules delete $pr --security-policy=$ARMOR --quiet" >&2
      exit 1 ;;
    esac
  done
fi
# The default rule first: a new policy's default ALLOWS everything.
run g compute security-policies rules update "$ARMOR_DEFAULT_PRIORITY" --security-policy="$ARMOR" \
  --action=deny-403 --description="default: deny"
if have g compute security-policies rules describe "$ARMOR_ALLOW_PRIORITY" --security-policy="$ARMOR"; then
  verb=update
else
  verb=create
fi
run g compute security-policies rules "$verb" "$ARMOR_ALLOW_PRIORITY" --security-policy="$ARMOR" \
  --expression="$ARMOR_EXPR" --action=allow --description="production egress (PROVISION_ALLOWED_SOURCE_RANGES)"
run g compute backend-services update "$PREFIX-bes-provision" --global --security-policy="$ARMOR"

say "url map (declarative: exactly two hosts, default = redirect; /_provision/* on the gateway host -> provision)"
URLMAP_YAML=$(mktemp); trap 'rm -f "$URLMAP_YAML"' EXIT
BES="https://www.googleapis.com/compute/v1/projects/$SANDBOX_PROJECT/global/backendServices"
cat > "$URLMAP_YAML" <<YAML
name: $PREFIX-urlmap
defaultUrlRedirect:
  hostRedirect: $GATEWAY_HOST
  httpsRedirect: true
  redirectResponseCode: MOVED_PERMANENTLY_DEFAULT
hostRules:
- hosts: ['$GATEWAY_HOST']
  pathMatcher: pm-gateway
- hosts: ['$AGENPAZ_HOST']
  pathMatcher: pm-agenpaz
pathMatchers:
- name: pm-gateway
  defaultService: $BES/$PREFIX-bes-gateway
  pathRules:
  - paths: ['/_provision/*']
    service: $BES/$PREFIX-bes-provision
- name: pm-agenpaz
  defaultService: $BES/$PREFIX-bes-agenpaz
YAML
sed 's/^/   /' "$URLMAP_YAML"
run g compute url-maps import "$PREFIX-urlmap" --source="$URLMAP_YAML" --global --quiet

say "https proxy + forwarding rule"
have g compute target-https-proxies describe "$PREFIX-https-proxy" --global \
  || run g compute target-https-proxies create "$PREFIX-https-proxy" --global \
       --url-map="$PREFIX-urlmap" --certificate-map="$PREFIX-certmap"
have g compute forwarding-rules describe "$PREFIX-https-fr" --global \
  || run g compute forwarding-rules create "$PREFIX-https-fr" --global \
       --load-balancing-scheme=EXTERNAL_MANAGED --address="$PREFIX-lb-ip" \
       --target-https-proxy="$PREFIX-https-proxy" --ports=443

say "http -> https redirect"
REDIR_YAML=$(mktemp); trap 'rm -f "$URLMAP_YAML" "$REDIR_YAML"' EXIT
cat > "$REDIR_YAML" <<YAML
name: $PREFIX-redirect
defaultUrlRedirect:
  redirectResponseCode: MOVED_PERMANENTLY_DEFAULT
  httpsRedirect: true
YAML
have g compute url-maps describe "$PREFIX-redirect" \
  || run g compute url-maps import "$PREFIX-redirect" --source="$REDIR_YAML" --global --quiet
have g compute target-http-proxies describe "$PREFIX-http-proxy" --global \
  || run g compute target-http-proxies create "$PREFIX-http-proxy" --url-map="$PREFIX-redirect" --global
have g compute forwarding-rules describe "$PREFIX-http-fr" --global \
  || run g compute forwarding-rules create "$PREFIX-http-fr" --global \
       --load-balancing-scheme=EXTERNAL_MANAGED --address="$PREFIX-lb-ip" \
       --target-http-proxy="$PREFIX-http-proxy" --ports=80

print_dns
