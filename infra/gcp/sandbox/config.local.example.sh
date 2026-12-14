# Copy to config.local.sh (gitignored) and fill in. NEVER commit the filled-in file: the repo is
# public and the owner's rule is no private IPs in committed files.
#
# config.sh PARSES this file and never runs it. Only comment lines, blank lines and the KEY=value lines below
# (each at most once) are accepted, with no quotes, spaces or anything else; any other line is refused.
#
#   SUBNET_RANGE     the Cloud Run subnet for direct VPC egress: an RFC 1918 /24 to /28 (a.b.c.d/nn)
#   PSA_RANGE_START  the first address of the RFC 1918 /20 reserved for Cloud SQL's private IP;
#                    it must be the range sandbox-backend's config/sandbox_identity.py holds (as a
#                    sha256), and must not overlap SUBNET_RANGE or prod's / staging's ranges
SUBNET_RANGE=
PSA_RANGE_START=
#
#   PROVISION_ALLOWED_SOURCE_RANGES  the source addresses Cloud Armor lets reach the sandbox `provision` service
#                    (setup_sandbox_lb.sh, policy sandbox-provision-allow; every other source gets 403). The
#                    real value is PRODUCTION's egress NAT address, as read by rollout step 3's probe, written
#                    as a /32 (comma-separated if there are several, at most 5, each /24 to /32 and public).
#                    Shape only (documentation range, refused if used): 203.0.113.<n>/32
#                    Empty is accepted by every script except setup_sandbox_lb.sh.
PROVISION_ALLOWED_SOURCE_RANGES=
