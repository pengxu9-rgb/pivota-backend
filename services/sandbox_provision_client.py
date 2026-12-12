"""Production's client for the sandbox's `provision` service (portal -> sandbox provisioning).

Design: the sandbox portal provisioning design, rev 2.3, sections 4.1 (what the sandbox
answers) and 4.2 (production's side). The wire contract (paths, claims, canonical body bytes, the JWS) is
services/sandbox_provision_contract.py; this module is the I/O around it:

* **Signing.** Production holds no private key. A Cloud KMS ``EC_SIGN_P256_SHA256`` key version signs the
  sha256 digest of the JWS signing input (``:asymmetricSign`` over the KMS REST API, authorised with
  google-auth Application Default Credentials). KMS answers a DER signature; ``contract.sign`` turns it
  into JWS's raw ``r || s``. The signer is injected, so tests sign with a local EC key.
* **The signer's threads.** Signing blocks (google-auth refreshes synchronously, the KMS call is a blocking
  HTTP call), and this runs inside production web. It runs on this module's OWN small pool (SIGN_WORKERS named
  threads, made on first use), never the event loop's default executor, so a slow KMS cannot fill the pool the
  rest of web shares. At most SIGN_MAX_IN_FLIGHT signings are running or waiting; one more is refused at once
  as ``signer_unavailable`` instead of queueing. A signing that outlives the deadline keeps its slot until its
  thread returns, which the token-refresh budget (TOKEN_REFRESH_SECONDS) and the KMS call's timeout bound.
* **Sending.** ``POST {PORTAL_SANDBOX_PROVISION_URL}/_provision/v1/<op>`` with exactly the bytes that were
  hashed into the token (``canonical_json(body)``), one 5 s deadline for the whole exchange, no redirects,
  and a capped answer.
* **Answers.** Each op's 200 answer is checked against its shape and returned typed. Every refusal is one
  :class:`SandboxProvisionError` with a short ``code``. A timeout, a connection error or a 5xx is one code,
  ``sandbox_unavailable`` (the portal says "The sandbox isn't answering").

Never logged, anywhere in this module: a request or answer body, a key, a key prefix, the token, a KMS
signature or an access token. A log line carries the op, the outcome code, the HTTP status and the latency.

Env (read when a client is built, never at import):
  PORTAL_SANDBOX_PROVISION_ENABLED   exactly "true" turns the portal routes on; anything else is off
  PORTAL_SANDBOX_PROVISION_KMS_KEY   the full cryptoKeyVersion resource name; its version number is the kid
  PORTAL_SANDBOX_PROVISION_URL       the sandbox's origin, default https://sandbox.mcp.pivota.cc
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from services import sandbox_provision_contract as contract

logger = logging.getLogger(__name__)

ENABLED_ENV = "PORTAL_SANDBOX_PROVISION_ENABLED"
KMS_KEY_ENV = "PORTAL_SANDBOX_PROVISION_KMS_KEY"
URL_ENV = "PORTAL_SANDBOX_PROVISION_URL"
DEFAULT_URL = "https://sandbox.mcp.pivota.cc"

#: The whole POST (connect, send, read the answer) must finish inside this.
REQUEST_DEADLINE_SECONDS = 5.0
#: One signing as the caller waits for it: KMS asymmetricSign, token refresh included.
SIGN_DEADLINE_SECONDS = 5.0
#: The KMS asymmetricSign HTTP call's own timeout (connect, read, write, pool), inside the thread.
KMS_HTTP_TIMEOUT_SECONDS = 5.0
#: The whole ADC token refresh (every HTTP call google-auth makes for it, retries included) inside the thread.
TOKEN_REFRESH_SECONDS = 5.0
#: The signer's own thread pool, and how many signings may be running or waiting on it at once.
SIGN_WORKERS = 2
SIGN_MAX_IN_FLIGHT = 4
SIGN_THREAD_PREFIX = "sandbox-provision-sign"
#: The sandbox's answers are small (a key list of at most a few rows); anything bigger is not an answer.
MAX_ANSWER_BYTES = 64 * 1024

KMS_API = "https://cloudkms.googleapis.com/v1/"
KMS_SCOPES = ("https://www.googleapis.com/auth/cloudkms",)
KMS_KEY_VERSION_RE = re.compile(
    r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/locations/[a-z0-9-]{1,63}/keyRings/[A-Za-z0-9_-]{1,63}"
    r"/cryptoKeys/[A-Za-z0-9_-]{1,63}/cryptoKeyVersions/([1-9][0-9]{0,9})$"
)

KEY_ID_MAX = 2**63 - 1  # api_keys.id / agent_identity_issuers.id are integer serials

# --- outcome codes ---------------------------------------------------------------------------------------

#: A timeout, a connection error, a 5xx: the sandbox isn't answering.
SANDBOX_UNAVAILABLE = "sandbox_unavailable"
#: The sandbox's provision service answered 404: it is dark (SANDBOX_PROVISION_ENABLED off) or not deployed.
SANDBOX_OFF = "sandbox_off"
#: KMS (or ADC) failed: production could not sign.
SIGNER_UNAVAILABLE = "signer_unavailable"
#: Production is not configured to call the sandbox (no or malformed KMS key name or URL).
NOT_CONFIGURED = "not_configured"
#: The sandbox answered something that is not one of its documented answers.
BAD_RESPONSE = "bad_response"
#: A request production refused to send (its body is over the contract's cap).
TOO_LARGE = "too_large"

#: The sandbox's refusals (routes/sandbox_provision.py): ``{"error": code}``. One code per status here; 404, 409
#: and 422 carry several and the body names which (see ``_interpret``).
_STATUS_CODES = {401: "unauthorized", 403: "not_owner", 413: TOO_LARGE, 429: "slow_down"}
_CONFLICT_CODES = frozenset({"too_many_agents", "too_many_keys", "idempotency_key_reused", "replayed",
                             "issuer_taken"})
_NOT_FOUND_CODES = frozenset({"key_not_found", "issuer_not_found"})
#: issuer.put's field refusals (invalid_<field>) and its JWKS refusal: passed on so the developer sees which.
JWKS_UNREACHABLE = "jwks_unreachable"
INVALID_FIELD_RE = re.compile(r"^invalid_[a-z_]{1,40}$")
INVALID_REQUEST = "invalid_request"


class SandboxProvisionError(Exception):
    """One refusal or failure. ``code`` is a short, fixed string, safe to log and to answer with;
    ``status`` is the sandbox's HTTP status when it answered one."""

    def __init__(self, code: str, status: Optional[int] = None):
        super().__init__(code)
        self.code = code
        self.status = status


# --- typed answers ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Created:
    """agent.create / key.create. ``key`` and ``prefix`` are set only when ``result == "created"``: the key
    exists in this object and in the one answer that passes it on, nowhere else."""

    result: str  # "created" | "already_done"
    agent_id: str
    key_id: int
    key: Optional[str] = None
    prefix: Optional[str] = None

    def __repr__(self) -> str:  # a stray log of the object must not print the key
        return "Created(result=%r, agent_id=%r, key_id=%r, key=%s)" % (
            self.result, self.agent_id, self.key_id, "<once>" if self.key else None)


@dataclass(frozen=True)
class KeyInfo:
    key_id: int
    prefix: str
    status: str
    created_at: Optional[str]
    last_used: Optional[str]


@dataclass(frozen=True)
class Readiness:
    issuer_registered: bool
    test_purchase_completed: bool


# --- configuration ----------------------------------------------------------------------------------------


def portal_provision_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Exactly "true" turns the portal's sandbox routes on; anything else ("True", "1", " true") is off.
    Read on every call."""
    env = os.environ if env is None else env
    return env.get(ENABLED_ENV) == "true"


def kid_for_key_version(name: str) -> str:
    """The kid production puts in the JWS header: the KMS key version number (so the sandbox's two pinned
    slots can be told apart during a rotation). Raises on anything but a full cryptoKeyVersion name."""
    m = KMS_KEY_VERSION_RE.match(name or "")
    if not m:
        raise SandboxProvisionError(NOT_CONFIGURED)
    return m.group(1)


def normalize_base_url(raw: str) -> str:
    """An https origin and nothing else: no userinfo, port only 443, no path, query or fragment."""
    value = (raw or "").strip()
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise SandboxProvisionError(NOT_CONFIGURED) from None
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or not host or parts.username is not None or parts.password is not None
            or port not in (None, 443) or parts.path not in ("", "/") or parts.query or parts.fragment
            or "@" in parts.netloc or "\\" in value):
        raise SandboxProvisionError(NOT_CONFIGURED)
    return "https://" + host


# --- the KMS signer ---------------------------------------------------------------------------------------


def _crc32c_table() -> Tuple[int, ...]:
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ 0x82F63B78 if crc & 1 else crc >> 1
        table.append(crc)
    return tuple(table)


_CRC32C_TABLE = _crc32c_table()


def crc32c(data: bytes) -> int:
    """CRC-32C (Castagnoli), as KMS uses for its integrity fields. Inputs here are 32-72 bytes."""
    crc = 0xFFFFFFFF
    for b in data:
        crc = _CRC32C_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


class KmsSigner:
    """``sign_der(signing_input) -> DER`` through Cloud KMS. Blocking (google-auth refreshes synchronously):
    the client runs it in a worker thread under a deadline.

    The request carries ``digestCrc32c`` and the answer must say ``verifiedDigestCrc32c``, name this key
    version, and carry a signature whose ``signatureCrc32c`` matches, as Google recommends for
    asymmetricSign. Any failure is :data:`SIGNER_UNAVAILABLE`; no KMS text reaches a log or an answer.
    """

    def __init__(self, key_version: str, *, credentials: Any = None,
                 transport: Optional[httpx.BaseTransport] = None, timeout: float = KMS_HTTP_TIMEOUT_SECONDS,
                 refresh_budget: float = TOKEN_REFRESH_SECONDS):
        self.kid = kid_for_key_version(key_version)
        self.key_version = key_version
        self._credentials = credentials
        self._transport = transport
        self._timeout = timeout
        self._refresh_budget = refresh_budget
        self._lock = threading.Lock()

    def _access_token(self) -> str:
        with self._lock:
            if self._credentials is None:
                import google.auth

                request = bounded_auth_request(self._refresh_budget)
                try:
                    self._credentials, _ = google.auth.default(scopes=list(KMS_SCOPES), request=request)
                finally:
                    request.session.close()
            creds = self._credentials
            if not getattr(creds, "valid", False) or not getattr(creds, "token", None):
                request = bounded_auth_request(self._refresh_budget)
                try:
                    creds.refresh(request)
                finally:
                    request.session.close()
            token = getattr(creds, "token", None)
        if not isinstance(token, str) or not token:
            raise SandboxProvisionError(SIGNER_UNAVAILABLE)
        return token

    def __call__(self, signing_input: bytes) -> bytes:
        try:
            return self._sign(signing_input)
        except SandboxProvisionError:
            raise
        except Exception:  # noqa: BLE001 - ADC, transport or decode failure: one opaque code
            raise SandboxProvisionError(SIGNER_UNAVAILABLE) from None

    def _sign(self, signing_input: bytes) -> bytes:
        digest = hashlib.sha256(signing_input).digest()
        payload = {"digest": {"sha256": base64.b64encode(digest).decode("ascii")},
                   "digestCrc32c": str(crc32c(digest))}
        headers = {"Authorization": "Bearer " + self._access_token(), "Content-Type": "application/json"}
        with httpx.Client(transport=self._transport, timeout=httpx.Timeout(self._timeout), follow_redirects=False,
                          trust_env=False) as http:
            resp = http.post(KMS_API + self.key_version + ":asymmetricSign", json=payload, headers=headers)
        if resp.status_code != 200:
            raise SandboxProvisionError(SIGNER_UNAVAILABLE, resp.status_code)
        doc = resp.json()
        if not isinstance(doc, dict) or doc.get("verifiedDigestCrc32c") is not True:
            raise SandboxProvisionError(SIGNER_UNAVAILABLE)
        if doc.get("name") != self.key_version:
            raise SandboxProvisionError(SIGNER_UNAVAILABLE)
        sig_b64, sig_crc = doc.get("signature"), doc.get("signatureCrc32c")
        if not isinstance(sig_b64, str) or not isinstance(sig_crc, (str, int)) or isinstance(sig_crc, bool):
            raise SandboxProvisionError(SIGNER_UNAVAILABLE)
        der = base64.b64decode(sig_b64, validate=True)
        if str(crc32c(der)) != str(sig_crc):
            raise SandboxProvisionError(SIGNER_UNAVAILABLE)
        contract.der_to_raw(der)  # a DER ECDSA P-256 signature, or this raises
        return der


_BOUNDED_REQUEST_CLASS: Any = None


def bounded_auth_request(budget: float) -> Any:
    """A google-auth transport Request whose calls all finish inside ``budget`` seconds from its creation: each
    call's timeout is the smaller of what google-auth asked for (its default is 120 s) and what is left, and a
    call with nothing left raises google-auth's TransportError before it is sent. Its requests session reads no
    proxy from the environment. Use one per refresh and close its session after."""
    global _BOUNDED_REQUEST_CLASS
    if _BOUNDED_REQUEST_CLASS is None:
        import google.auth.exceptions
        import google.auth.transport.requests

        class _BoundedRequest(google.auth.transport.requests.Request):
            def __init__(self, seconds: float):
                super().__init__()
                self.session.trust_env = False
                self.ends_at = time.monotonic() + seconds

            def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
                remaining = self.ends_at - time.monotonic()
                if remaining <= 0:
                    raise google.auth.exceptions.TransportError("the token refresh budget is spent")
                bounded = remaining if timeout is None else min(float(timeout), remaining)
                return super().__call__(url, method=method, body=body, headers=headers, timeout=bounded, **kwargs)

        _BOUNDED_REQUEST_CLASS = _BoundedRequest
    return _BOUNDED_REQUEST_CLASS(budget)


# --- the signer's own threads -----------------------------------------------------------------------------

_sign_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
_sign_pool_lock = threading.Lock()
_sign_slots = threading.BoundedSemaphore(SIGN_MAX_IN_FLIGHT)


def _sign_executor() -> concurrent.futures.ThreadPoolExecutor:
    """The signer's pool: SIGN_WORKERS named threads, made on first use, one per process."""
    global _sign_pool
    with _sign_pool_lock:
        if _sign_pool is None:
            _sign_pool = concurrent.futures.ThreadPoolExecutor(max_workers=SIGN_WORKERS,
                                                               thread_name_prefix=SIGN_THREAD_PREFIX)
        return _sign_pool


async def run_signing(fn: Callable[..., Any], *args: Any, deadline: float) -> Any:
    """``fn(*args)`` on the signer's pool, waited for at most ``deadline`` seconds. With SIGN_MAX_IN_FLIGHT
    signings already running or waiting, :data:`SIGNER_UNAVAILABLE` at once and ``fn`` never runs. The slot is
    given back when the thread is done with ``fn`` (or when a waiting one is cancelled), not when the caller
    stops waiting, so a stuck KMS cannot pile threads up behind the deadline."""
    slots = _sign_slots  # the slot goes back to the semaphore it was taken from
    if not slots.acquire(blocking=False):
        raise SandboxProvisionError(SIGNER_UNAVAILABLE)
    try:
        future = _sign_executor().submit(fn, *args)
    except BaseException:
        slots.release()
        raise
    future.add_done_callback(lambda _done: slots.release())
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), deadline)
    finally:
        future.cancel()  # a signing still waiting for a thread never starts; a running one is left to finish


_signers: Dict[str, KmsSigner] = {}
_signers_lock = threading.Lock()


def _kms_signer(key_version: str) -> KmsSigner:
    """One signer per key version per process, so ADC credentials (and their token) are reused."""
    with _signers_lock:
        signer = _signers.get(key_version)
        if signer is None:
            signer = _signers[key_version] = KmsSigner(key_version)
        return signer


# --- answer checks ----------------------------------------------------------------------------------------


def _positive_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= KEY_ID_MAX:
        raise SandboxProvisionError(BAD_RESPONSE)
    return value


def _agent_id(value: Any) -> str:
    if not isinstance(value, str) or not contract.AGENT_ID_RE.match(value):
        raise SandboxProvisionError(BAD_RESPONSE)
    return value


def _short_text(value: Any, *, optional: bool = False, limit: int = 64) -> Optional[str]:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value or len(value) > limit:
        raise SandboxProvisionError(BAD_RESPONSE)
    return value


def _created(doc: Mapping[str, Any], *, agent_id: Optional[str]) -> Created:
    """agent.create (agent_id None: the sandbox names it) or key.create (agent_id: it must not change)."""
    result = doc.get("result")
    if result not in ("created", "already_done"):
        raise SandboxProvisionError(BAD_RESPONSE)
    if agent_id is None:
        got_agent = _agent_id(doc.get("agent_id"))
    else:
        got_agent = agent_id
        if "agent_id" in doc and doc.get("agent_id") != agent_id:
            raise SandboxProvisionError(BAD_RESPONSE)
    key_id = _positive_int(doc.get("key_id"))
    if result == "already_done":
        if doc.get("key") is not None or doc.get("prefix") is not None:
            raise SandboxProvisionError(BAD_RESPONSE)  # a repeat never carries a key
        return Created(result=result, agent_id=got_agent, key_id=key_id)
    key, prefix = doc.get("key"), doc.get("prefix")
    if not isinstance(key, str) or not contract.TEST_KEY_RE.match(key):
        raise SandboxProvisionError(BAD_RESPONSE)
    if not isinstance(prefix, str) or not 0 < len(prefix) <= 20 or not key.startswith(prefix):
        raise SandboxProvisionError(BAD_RESPONSE)
    return Created(result=result, agent_id=got_agent, key_id=key_id, key=key, prefix=prefix)


def _key_list(doc: Mapping[str, Any]) -> List[KeyInfo]:
    rows = doc.get("keys")
    if not isinstance(rows, list) or len(rows) > 100:
        raise SandboxProvisionError(BAD_RESPONSE)
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise SandboxProvisionError(BAD_RESPONSE)
        out.append(KeyInfo(
            key_id=_positive_int(row.get("key_id")),
            prefix=_short_text(row.get("prefix"), limit=20),
            status=_short_text(row.get("status"), limit=20),
            created_at=_short_text(row.get("created_at"), optional=True),
            last_used=_short_text(row.get("last_used"), optional=True),
        ))
    return out


def _readiness(doc: Mapping[str, Any]) -> Readiness:
    issuer, purchase = doc.get("issuer_registered"), doc.get("test_purchase_completed")
    if not isinstance(issuer, bool) or not isinstance(purchase, bool):
        raise SandboxProvisionError(BAD_RESPONSE)
    return Readiness(issuer_registered=issuer, test_purchase_completed=purchase)


def _plain_result(doc: Mapping[str, Any], expected: str) -> Dict[str, Any]:
    """key.revoke answers {"result": "revoked"}, issuer.put {"result": "registered", "issuer_id"} and
    issuer.delete {"result": "removed", "issuer_id"}; only the result word and the issuer's id are passed on."""
    if doc.get("result") != expected:
        raise SandboxProvisionError(BAD_RESPONSE)
    result = expected
    out: Dict[str, Any] = {"result": result}
    if doc.get("issuer_id") is not None:
        out["issuer_id"] = _positive_int(doc.get("issuer_id"))
    return out


# --- the client -------------------------------------------------------------------------------------------


Signer = Callable[[bytes], bytes]


class SandboxProvisionClient:
    """Signs and sends one provision op; returns its typed answer or raises :class:`SandboxProvisionError`.

    ``signer(signing_input) -> DER`` may block (KMS): it runs on the signer's own bounded pool
    (:func:`run_signing`) under ``sign_deadline``. ``transport`` is for tests (an ``httpx.MockTransport``)."""

    def __init__(self, *, base_url: str, signer: Signer, kid: Optional[str],
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 deadline: float = REQUEST_DEADLINE_SECONDS, sign_deadline: float = SIGN_DEADLINE_SECONDS,
                 clock: Callable[[], float] = time.time):
        self.base_url = normalize_base_url(base_url)
        self._signer = signer
        self._kid = kid
        self._transport = transport
        self._deadline = deadline
        self._sign_deadline = sign_deadline
        self._clock = clock

    # -- one op ------------------------------------------------------------------------------------------

    async def _token(self, op: str, sub: str, body: bytes) -> str:
        claims = contract.build_claims(op=op, sub=sub, body=body, now=int(self._clock()))
        try:
            return await run_signing(contract.sign, claims, self._signer, self._kid, deadline=self._sign_deadline)
        except SandboxProvisionError:
            raise
        except Exception:  # noqa: BLE001 - deadline, or a signer that is not a KmsSigner failing
            raise SandboxProvisionError(SIGNER_UNAVAILABLE) from None

    async def _post(self, op: str, body: bytes, token: str) -> Tuple[int, bytes]:
        headers = {"Authorization": contract.BEARER + token, "Content-Type": "application/json",
                   "Accept": "application/json"}
        url = self.base_url + contract.op_path(op)
        async with httpx.AsyncClient(transport=self._transport, timeout=self._deadline, follow_redirects=False,
                                     trust_env=False) as http:
            async with http.stream("POST", url, content=body, headers=headers) as resp:
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes():  # decoded: the cap bounds what we parse
                    size += len(chunk)
                    if size > MAX_ANSWER_BYTES:
                        raise SandboxProvisionError(BAD_RESPONSE, resp.status_code)
                    chunks.append(chunk)
                return resp.status_code, b"".join(chunks)

    async def call(self, op: str, *, sub: str, body: Mapping[str, Any]) -> Dict[str, Any]:
        """The op's raw 200 answer (a JSON object), or a SandboxProvisionError."""
        started = time.monotonic()
        status: Optional[int] = None
        outcome = "ok"
        try:
            raw = contract.canonical_json(dict(body))
            if len(raw) > contract.MAX_BODY_BYTES:
                raise SandboxProvisionError(TOO_LARGE)
            token = await self._token(op, sub, raw)
            try:
                status, answer = await asyncio.wait_for(self._post(op, raw, token), self._deadline)
            except SandboxProvisionError:
                raise
            except (asyncio.TimeoutError, httpx.TransportError):
                raise SandboxProvisionError(SANDBOX_UNAVAILABLE) from None
            return self._interpret(status, answer)
        except SandboxProvisionError as exc:
            outcome = exc.code
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            logger.info("sandbox_provision op=%s outcome=%s status=%s ms=%d", op, outcome, status,
                        int((time.monotonic() - started) * 1000))

    @staticmethod
    def _interpret(status: int, answer: bytes) -> Dict[str, Any]:
        if status >= 500:
            raise SandboxProvisionError(SANDBOX_UNAVAILABLE, status)
        try:
            doc = json.loads(answer.decode("utf-8")) if answer else None
        except (ValueError, UnicodeDecodeError):
            doc = None
        if status == 200:
            if not isinstance(doc, dict):
                raise SandboxProvisionError(BAD_RESPONSE, status)
            return doc
        code = doc.get("error") if isinstance(doc, dict) else None
        if status == 404:
            # The sandbox's service dark answers {"detail": "Not Found"}: no "error" field at all. Its own 404s
            # name what was not found; anything else is not one of its answers.
            if not isinstance(doc, dict) or "error" not in doc:
                raise SandboxProvisionError(SANDBOX_OFF, status)
            raise SandboxProvisionError(code if code in _NOT_FOUND_CODES else BAD_RESPONSE, status)
        if status == 409:
            raise SandboxProvisionError(code if code in _CONFLICT_CODES else BAD_RESPONSE, status)
        if status == 422:
            named = isinstance(code, str) and (code == JWKS_UNREACHABLE or INVALID_FIELD_RE.match(code) is not None)
            raise SandboxProvisionError(code if named else INVALID_REQUEST, status)
        # 400 bad_request (production checks every body first, so it is a bug, not the user's) and any other
        # status: bad_response.
        raise SandboxProvisionError(_STATUS_CODES.get(status, BAD_RESPONSE), status)

    # -- the ops -----------------------------------------------------------------------------------------

    async def agent_create(self, *, sub: str, name: str, idempotency_key: str) -> Created:
        _check_idempotency_key(idempotency_key)
        doc = await self.call("agent.create", sub=sub, body={"name": name, "idempotency_key": idempotency_key})
        return _created(doc, agent_id=None)

    async def key_create(self, *, sub: str, agent_id: str, idempotency_key: str) -> Created:
        _check_idempotency_key(idempotency_key)
        doc = await self.call("key.create", sub=sub,
                              body={"agent_id": _request_agent_id(agent_id), "idempotency_key": idempotency_key})
        return _created(doc, agent_id=agent_id)

    async def key_list(self, *, sub: str, agent_id: str) -> List[KeyInfo]:
        return _key_list(await self.call("key.list", sub=sub, body={"agent_id": _request_agent_id(agent_id)}))

    async def key_revoke(self, *, sub: str, agent_id: str, key_id: int) -> None:
        body = {"agent_id": _request_agent_id(agent_id), "key_id": _request_int(key_id)}
        _plain_result(await self.call("key.revoke", sub=sub, body=body), "revoked")

    async def issuer_put(self, *, sub: str, agent_id: str, registration: Mapping[str, Any]) -> Dict[str, Any]:
        body = {k: v for k, v in registration.items() if v is not None}
        body["agent_id"] = _request_agent_id(agent_id)
        return _plain_result(await self.call("issuer.put", sub=sub, body=body), "registered")

    async def issuer_delete(self, *, sub: str, agent_id: str, issuer_id: int) -> Dict[str, Any]:
        body = {"agent_id": _request_agent_id(agent_id), "issuer_id": _request_int(issuer_id)}
        return _plain_result(await self.call("issuer.delete", sub=sub, body=body), "removed")

    async def readiness_get(self, *, sub: str, agent_id: str) -> Readiness:
        return _readiness(await self.call("readiness.get", sub=sub, body={"agent_id": _request_agent_id(agent_id)}))


def _check_idempotency_key(value: str) -> None:
    if not isinstance(value, str) or not contract.IDEMPOTENCY_KEY_RE.match(value):
        raise ValueError("idempotency_key must be 8-64 of [A-Za-z0-9._:-]")


def _request_agent_id(value: str) -> str:
    if not isinstance(value, str) or not contract.AGENT_ID_RE.match(value):
        raise ValueError("a sandbox agent id is agent_<16 hex>")
    return value


def _request_int(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= KEY_ID_MAX:
        raise ValueError("an id is a positive integer")
    return value


def client_from_env(env: Optional[Mapping[str, str]] = None) -> SandboxProvisionClient:
    """The production client: the KMS key version from PORTAL_SANDBOX_PROVISION_KMS_KEY signs, and the
    sandbox origin is PORTAL_SANDBOX_PROVISION_URL (default https://sandbox.mcp.pivota.cc). A missing or
    malformed setting raises :data:`NOT_CONFIGURED` before anything is signed or sent."""
    env = os.environ if env is None else env
    key_version = (env.get(KMS_KEY_ENV) or "").strip()
    signer = _kms_signer(key_version) if KMS_KEY_VERSION_RE.match(key_version) else None
    if signer is None:
        raise SandboxProvisionError(NOT_CONFIGURED)
    return SandboxProvisionClient(base_url=(env.get(URL_ENV) or "").strip() or DEFAULT_URL,
                                  signer=signer, kid=signer.kid)
