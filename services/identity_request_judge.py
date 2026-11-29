"""The same-product judge inside a request (ADR-032 Amendment 1 items 1 and 9, Amendment 2).

The gateway calls POST /internal/identity/v1/judge (routes/identity_request_judge.py) while it
builds a get_offers answer. This module is that endpoint's engine; the rules are the offline
judge's own (services/identity_live_judge), unchanged:

  1. Rules first, for every candidate, before any model call: normalise, then every veto. A vetoed
     pair is ended by lj.judge itself and makes NO model call. A pair whose two listings do not
     both read as Shopify listings (identity_judge_gemini.shopify_pair, the one source whose
     written terms allow a model vendor) makes no call either: not_shown, reason `source_terms`.
     A veto that cannot run (the normaliser raised) is not_shown too (Amendment 1 item 1).
  2. Two agents per remaining pair, the matcher and the sceptic IN PARALLEL, on two DIFFERENT
     models (Amendment 2 item 2: gemini-4-hydrogen and gemini-3.8-flash, the prompt texts scored
     offline on 28 November). Pairs run concurrently under a semaphore (default 8).
  3. lj.judge combines the answers (vetoes on, verifier, grounding): the request path never uses
     judge_agents_only.

The whole call is bounded by the request's deadline (the client's deadline_ms, capped at
MAX_DEADLINE_MS). Each model call's timeout is the time left; a pair unfinished at the deadline,
or whose call ran out of time, is not_shown with reason `deadline`.

The async agent (AsyncGeminiAgent) builds its request exactly as the offline GeminiAgent does
(identity_judge_gemini.build_request: role text, product-data fence, answer schema) and reads the
reply the same way (read_response: modelVersion must be the model asked for, one candidate,
finish STOP, not blocked; parse_agent_answer). Unlike the offline agent it never retries: a 429,
a 5xx, any other HTTP error, a timeout or an unparseable reply is an agent error, and the pair is
not shown. The offline GeminiAgent and its defaults are untouched.

Nothing here logs or returns listing text, titles, URLs or prices: results carry verdicts,
reason tokens and per-field agreement readings only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from services import identity_judge_gemini as jg
from services import identity_live_judge as lj

logger = logging.getLogger(__name__)

MODE_ENV = "IDENTITY_REQUEST_JUDGE"
MODES = ("off", "shadow", "on")
MATCHER_MODEL_ENV = "IDENTITY_REQUEST_JUDGE_MATCHER_MODEL"
SCEPTIC_MODEL_ENV = "IDENTITY_REQUEST_JUDGE_SCEPTIC_MODEL"
CONCURRENCY_ENV = "IDENTITY_REQUEST_JUDGE_CONCURRENCY"

DEFAULT_MATCHER_MODEL = "gemini-4-hydrogen"
DEFAULT_SCEPTIC_MODEL = "gemini-3.8-flash"
DEFAULT_CONCURRENCY = 8
MAX_CONCURRENCY = 8
MAX_CANDIDATES = 8
MAX_DEADLINE_MS = 2500  # the server's cap on the client's deadline_ms

JUDGE_VERSION = f"rj.v1/{lj.JUDGE_VERSION}"
LOG_EVENT = "identity_request_judge"
MAX_LOGGED_REQUEST_ID = 128
REASON_DEADLINE = "deadline"
REASON_SOURCE_TERMS = "source_terms"
REASON_VETO_ERROR = "veto:error"
REASON_ERROR = "error"
VERDICTS = ("confirmed", "likely", "not_shown")

AsyncPost = Callable[[str, Dict[str, Any], float], Awaitable[Dict[str, Any]]]


# --- switches and configuration ---------------------------------------------------------------

def mode() -> str:
    """IDENTITY_REQUEST_JUDGE, read per call: off (default, and for any unknown value), shadow, on."""
    v = str(os.getenv(MODE_ENV) or "").strip().lower()
    return v if v in MODES else "off"


class JudgeMisconfigured(ValueError):
    """The judge cannot start: a model id is not a Gemini id, or both roles name one model."""


def check_models(matcher_model: str, sceptic_model: str) -> None:
    for m in (matcher_model, sceptic_model):
        if not isinstance(m, str) or not m.startswith("gemini-"):
            raise JudgeMisconfigured(f"not a Gemini model id: {m!r}")
    if matcher_model == sceptic_model:
        raise JudgeMisconfigured("the matcher and the sceptic must be two different models")


def request_models() -> Tuple[str, str]:
    """(matcher, sceptic) model ids: the defaults, or the env overrides. Refuses equal models."""
    matcher = str(os.getenv(MATCHER_MODEL_ENV) or "").strip() or DEFAULT_MATCHER_MODEL
    sceptic = str(os.getenv(SCEPTIC_MODEL_ENV) or "").strip() or DEFAULT_SCEPTIC_MODEL
    check_models(matcher, sceptic)
    return matcher, sceptic


def concurrency() -> int:
    """Pairs judged at once: IDENTITY_REQUEST_JUDGE_CONCURRENCY clamped to 1..MAX_CONCURRENCY."""
    raw = str(os.getenv(CONCURRENCY_ENV) or "").strip()
    try:
        n = int(raw) if raw else DEFAULT_CONCURRENCY
    except ValueError:
        return DEFAULT_CONCURRENCY
    return max(1, min(MAX_CONCURRENCY, n))


def effective_deadline_ms(client_ms: int) -> int:
    """The client's deadline, capped at MAX_DEADLINE_MS (never below 0)."""
    return max(0, min(int(client_ms), MAX_DEADLINE_MS))


# --- the async agent --------------------------------------------------------------------------

class AgentTimeout(RuntimeError):
    """The call did not answer before the request's deadline."""


class AgentHTTPError(RuntimeError):
    """The model endpoint answered with a status other than 200. Never retried."""


_clients: Dict[int, Any] = {}


def _shared_client() -> Any:
    """One httpx.AsyncClient per event loop, so calls reuse connections."""
    import httpx

    loop = asyncio.get_running_loop()
    client = _clients.get(id(loop))
    if client is None or client.is_closed:
        client = httpx.AsyncClient()
        _clients.clear()  # a client belongs to the loop that made it
        _clients[id(loop)] = client
    return client


async def vertex_post_async(model: str, request: Dict[str, Any], timeout_s: float, *,
                            client: Any = None) -> Dict[str, Any]:
    """One POST through the backend's Gemini transport (services/vertex_gemini), async, no retry."""
    import httpx

    from services import vertex_gemini

    url = vertex_gemini.generate_content_url(model)
    headers = await vertex_gemini.auth_headers()
    try:
        resp = await (client or _shared_client()).post(url, json=request, headers=headers, timeout=timeout_s)
    except httpx.TimeoutException as exc:
        raise AgentTimeout("timeout") from exc
    if resp.status_code != 200:
        raise AgentHTTPError(f"http {resp.status_code}")
    return resp.json()


class AsyncGeminiAgent:
    """One role on one model, for the request path. `await agent(view, deadline=t)` returns the
    parsed answer or raises (the judge then does not show the pair). `deadline` is a
    time.monotonic() instant; the call's timeout is the time left until it."""

    def __init__(self, role: str, model: str, *, thinking: str = jg.DEFAULT_THINKING,
                 post: Optional[AsyncPost] = None, clock: Callable[[], float] = time.monotonic):
        if role not in lj.ROLES:
            raise ValueError(f"unknown role {role!r}")
        if not isinstance(model, str) or not model.startswith("gemini-"):
            raise ValueError(f"not a Gemini model id: {model!r}")
        if thinking not in jg.THINKING_LEVELS:
            raise ValueError(f"unknown thinking level {thinking!r}")
        self.role, self.model, self.thinking = role, model, thinking
        self._post, self._clock = post or vertex_post_async, clock

    async def __call__(self, view: Mapping[str, Any], *, deadline: float) -> Dict[str, Any]:
        if not jg.shopify_pair(view):
            raise jg.SourceNotAllowed("a listing is not from a source whose terms allow a model vendor")
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise AgentTimeout("no time left")
        request = jg.build_request(self.role, view, self.thinking)
        try:
            payload = await asyncio.wait_for(self._post(self.model, request, remaining), timeout=remaining)
        except asyncio.TimeoutError as exc:
            raise AgentTimeout("timeout") from exc
        _text, _finish, problem = jg.read_response(payload, self.model)
        if problem:
            raise lj.AnswerError(problem)
        answer = lj.parse_agent_answer(_text)
        if answer is None:
            raise lj.AnswerError("not one JSON object")
        return answer


AsyncAgent = Callable[..., Awaitable[Optional[Mapping[str, Any]]]]


# --- field readings and grain -----------------------------------------------------------------

def field_readings(a: lj.Read, b: lj.Read) -> Dict[str, str]:
    """What the normaliser reads on both sides, per field: agree, differ, unknown or
    not_applicable. Values only, never the text they were read from."""
    def known(x: Any, y: Any) -> str:
        if x and y:
            return "agree" if x == y else "differ"
        return "unknown"

    size = ("unknown" if a.size is None or b.size is None
            else "agree" if a.size == b.size else "differ")
    if not a.shade and not b.shade:
        shade = "not_applicable"
    else:
        shade = known(a.shade, b.shade)
    if lj.price_checkable(a, b):
        lo, hi = lj.PRICE_BAND
        price = "agree" if lo <= a.price / b.price <= hi else "differ"
    else:
        price = "unknown"
    return {
        "brand": known(a.brand, b.brand),
        "line": "agree" if lj._overlap(a, b) >= lj.LINE_OVERLAP_MIN else "unknown",
        "size": size,
        "shade": shade,
        "form": "agree" if a.conflicts == b.conflicts else "differ",
        "price": price,
    }


def grain(fields: Mapping[str, str]) -> str:
    """variant when every required variant field (ADR-032 M3: net content, and shade where a side
    names one) agreed on both sides from the normaliser; else family."""
    return "variant" if fields.get("size") == "agree" and fields.get("shade") in ("agree", "not_applicable") \
        else "family"


def reason_token(reason: str) -> str:
    """A reason without the free text of a dropped answer ("matcher:dropped:<why>" -> "matcher:dropped")."""
    return ":".join(reason.split(":")[:2]) if ":dropped:" in reason else reason


# --- the runner -------------------------------------------------------------------------------

def _never_called(view: Mapping[str, Any]) -> None:
    raise AssertionError("an agent was called on a vetoed pair")


def _replay(answer: Optional[Mapping[str, Any]], error: Optional[BaseException]) -> lj.Agent:
    def agent(view: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
        if error is not None:
            raise error
        return answer
    return agent


class RequestJudge:
    """The matcher and the sceptic for the request path, on two different models."""

    def __init__(self, matcher: AsyncAgent, sceptic: AsyncAgent, *, matcher_model: str, sceptic_model: str,
                 max_concurrency: int = DEFAULT_CONCURRENCY, clock: Callable[[], float] = time.monotonic):
        check_models(matcher_model, sceptic_model)
        if not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self.matcher, self.sceptic = matcher, sceptic
        self.models = {"matcher": matcher_model, "sceptic": sceptic_model}
        self.prompt_versions = dict(lj.PROMPT_VERSIONS)
        self.max_concurrency = max_concurrency
        self._clock = clock

    @classmethod
    def from_env(cls, *, post: Optional[AsyncPost] = None, matcher_model: Optional[str] = None,
                 sceptic_model: Optional[str] = None, max_concurrency: Optional[int] = None) -> "RequestJudge":
        """The request-path judge as configured (raises JudgeMisconfigured)."""
        m_env, s_env = request_models()
        m, s = matcher_model or m_env, sceptic_model or s_env
        check_models(m, s)
        kw = {"post": post} if post else {}
        return cls(AsyncGeminiAgent("matcher", m, **kw), AsyncGeminiAgent("sceptic", s, **kw),
                   matcher_model=m, sceptic_model=s,
                   max_concurrency=max_concurrency if max_concurrency is not None else concurrency())

    async def _ask(self, agent: AsyncAgent, view: Mapping[str, Any], deadline: float):
        try:
            return await agent(view, deadline=deadline), None
        except Exception as exc:  # an agent error: the pair is not shown
            return None, exc

    async def run(self, views: Sequence[Mapping[str, Any]], *, deadline_ms: int) -> Dict[str, Any]:
        """Judge each {pair_id, a, b} view. Returns {results, deadline_hit, stages_ms, calls}; results
        are in view order, each {index, verdict, reasons, fields, grain, elapsed_ms}."""
        start = self._clock()
        deadline = start + effective_deadline_ms(deadline_ms) / 1000.0
        results: List[Optional[Dict[str, Any]]] = [None] * len(views)
        fields: List[Dict[str, str]] = [{} for _ in views]
        calls = [0]

        def finish(i: int, verdict: str, reasons: Sequence[str]) -> None:
            results[i] = {"index": i, "verdict": verdict, "reasons": [reason_token(r) for r in reasons],
                          "fields": fields[i], "grain": grain(fields[i]),
                          "elapsed_ms": int(round((self._clock() - start) * 1000))}

        # 1. rules, for every pair, before any model call
        to_agents: List[int] = []
        for i, view in enumerate(views):
            try:
                a, b = lj.normalise(view["a"]), lj.normalise(view["b"])
                vetoed = lj.vetoes(a, b)
                fields[i] = field_readings(a, b)
            except Exception:  # a veto that cannot run: not shown
                finish(i, "not_shown", [REASON_VETO_ERROR])
                continue
            if vetoed:
                out = lj.judge(view, _never_called, _never_called)  # judge ends it on the veto
                finish(i, out["verdict"], out["reasons"])
            elif not jg.shopify_pair(view):
                finish(i, "not_shown", [REASON_SOURCE_TERMS])
            else:
                to_agents.append(i)
        rules_done = self._clock()

        # 2. the two agents, roles in parallel, pairs under the semaphore, all under the deadline
        sem = asyncio.Semaphore(self.max_concurrency)
        timed_out: List[int] = []

        async def one(i: int) -> None:
            view = views[i]
            async with sem:
                calls[0] += 2
                (m, m_err), (s, s_err) = await asyncio.gather(
                    self._ask(self.matcher, view, deadline), self._ask(self.sceptic, view, deadline))
            if isinstance(m_err, AgentTimeout) or isinstance(s_err, AgentTimeout):
                timed_out.append(i)
                finish(i, "not_shown", [REASON_DEADLINE])
                return
            out = lj.judge(view, _replay(m, m_err), _replay(s, s_err))
            finish(i, out["verdict"], out["reasons"])

        tasks = {i: asyncio.create_task(one(i)) for i in to_agents}
        pending: set = set()
        if tasks:
            _done, pending = await asyncio.wait(tasks.values(), timeout=max(0.0, deadline - self._clock()))
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        for i, t in tasks.items():
            if results[i] is not None:
                continue
            if t in pending:
                finish(i, "not_shown", [REASON_DEADLINE])
            else:  # the pair's task failed outside the agents: not shown
                finish(i, "not_shown", [REASON_ERROR])
        end = self._clock()
        return {
            "results": results,
            "deadline_hit": bool(pending) or bool(timed_out),
            "calls": calls[0],
            "stages_ms": {"rules_ms": int(round((rules_done - start) * 1000)),
                          "agents_ms": int(round((end - rules_done) * 1000)),
                          "total_ms": int(round((end - start) * 1000))},
        }


# --- the log line and latency summaries -------------------------------------------------------

def log_call(*, request_id: str, mode_: str, run: Mapping[str, Any], models: Mapping[str, str],
             stages_ms: Mapping[str, int]) -> Dict[str, Any]:
    """One structured line per call: ids, counts and timings only, never listing text."""
    by_verdict = {v: 0 for v in VERDICTS}
    by_reason: Dict[str, int] = {}
    for r in run.get("results") or []:
        by_verdict[r["verdict"]] = by_verdict.get(r["verdict"], 0) + 1
        for reason in set(r.get("reasons") or []):
            by_reason[reason] = by_reason.get(reason, 0) + 1
    line = {"event": LOG_EVENT, "request_id": str(request_id)[:MAX_LOGGED_REQUEST_ID], "mode": mode_, "judge_version": JUDGE_VERSION,
            "models": dict(models), "pairs": len(run.get("results") or []), "calls": run.get("calls", 0),
            "by_verdict": by_verdict, "by_reason": dict(sorted(by_reason.items())),
            "stages_ms": dict(stages_ms), "deadline_hit": bool(run.get("deadline_hit"))}
    logger.info(json.dumps(line, sort_keys=True, separators=(",", ":")))
    return line


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """The nearest-rank q-th percentile (0 < q <= 100), or None for no values."""
    if not values:
        return None
    if not 0 < q <= 100:
        raise ValueError("q must be in (0, 100]")
    ordered = sorted(values)
    rank = -(-len(ordered) * q // 100)  # ceil
    return ordered[max(0, int(rank) - 1)]
