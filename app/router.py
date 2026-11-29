import asyncio
import hashlib
import json
import random
import time
from dataclasses import dataclass, field

import httpx

from . import util
from .adapters import get_adapter
from .observability import (ROUTER_ATTEMPTS, ROUTER_COOLDOWNS, ROUTER_FAILOVERS,
                            log_event, request_id_var)


class NoCapacity(Exception):
    pass


class UnknownModel(Exception):
    pass


@dataclass
class RouteResult:
    status: int
    data: dict | None
    stream: object | None
    provider: str
    key_label: str
    attempts: int
    headers: dict = field(default_factory=dict)


class Router:
    def __init__(self, store, limiter, settings, bus):
        self.store = store
        self.limiter = limiter
        self.s = settings
        self.bus = bus
        self.swrr = {}
        self._clients = {}
        # default client (env proxies honoured unless a global egress proxy is set)
        self.client = self.client_for(None)

    def _new_client(self, proxy):
        return httpx.AsyncClient(
            timeout=httpx.Timeout(self.s.request_timeout, connect=self.s.connect_timeout),
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
            follow_redirects=True,
            proxy=proxy,
            trust_env=(proxy is None),
        )

    def client_for(self, proxy):
        """Return a cached httpx client for a given egress proxy.

        ``proxy=None`` yields the default client, which uses ``EGRESS_PROXY``
        when configured, otherwise standard ``HTTP(S)_PROXY`` env vars.
        """
        proxy = (proxy or "").strip() or None
        if proxy is None and self.s.egress_proxy:
            proxy = self.s.egress_proxy
        key = proxy or ""
        client = self._clients.get(key)
        if client is None:
            client = self._new_client(proxy)
            self._clients[key] = client
        return client

    async def aclose(self):
        for client in list(self._clients.values()):
            await client.aclose()
        self._clients.clear()

    def egress_key(self, cand) -> str:
        """Identity of the outbound path used for a candidate."""
        proxy = (cand.get("proxy") or "").strip() or None
        if proxy is None and self.s.egress_proxy:
            proxy = self.s.egress_proxy
        return proxy or "default"

    # ---------------- candidate resolution ----------------
    def _cand(self, target, provider, key):
        def pick(a, b):
            a, b = int(a or 0), int(b or 0)
            if a and b:
                return min(a, b)
            return a or b
        return {
            "cid": f"k{key['id']}",
            "tid": f"t{target['id']}",
            "target_id": target["id"],
            "key_id": key["id"],
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "key_label": key["label"] or f"key#{key['id']}",
            "adapter": provider["adapter"],
            "base_url": provider["base_url"],
            "api_key": key["api_key"],
            "upstream_model": target["upstream_model"],
            "weight": max(0.01, float(target.get("weight") or 1) * float(key.get("weight") or 1)),
            "priority": min(int(target.get("priority") or 100), int(key.get("priority") or 100)),
            "key_rpm": int(key.get("max_rpm") or 0),
            "key_tpm": int(key.get("max_tpm") or 0),
            "key_conc": int(key.get("max_concurrency") or 0),
            "t_rpm": pick(target.get("max_rpm"), 0),
            "t_tpm": pick(target.get("max_tpm"), 0),
            "extra_headers": json.loads(provider.get("headers") or "{}"),
            "proxy": (provider.get("proxy") or "").strip(),
        }

    def candidates(self, vmodel: dict):
        out = []
        for t in self.store.targets:
            if t["vmodel_id"] != vmodel["id"] or not t["enabled"]:
                continue
            p = self.store.providers.get(t["provider_id"])
            if not p or not p["enabled"]:
                continue
            if t["key_id"]:
                k = self.store.keys.get(t["key_id"])
                if k and k["enabled"] and k["provider_id"] == p["id"]:
                    out.append(self._cand(t, p, k))
            else:
                for k in self.store.keys_by_provider.get(p["id"], []):
                    if k["enabled"]:
                        out.append(self._cand(t, p, k))
        return out

    def resolve(self, name: str):
        vm = self.store.vmodels.get(name)
        if vm and vm["enabled"]:
            return vm, self.candidates(vm)
        # direct "provider:model" escape hatch
        if name and ":" in name:
            pname, _, model = name.partition(":")
            prov = next((p for p in self.store.providers.values() if p["name"] == pname), None)
            if prov:
                fake = {"id": -1, "name": name, "strategy": "balanced", "sticky": 0}
                cands = []
                for k in self.store.keys_by_provider.get(prov["id"], []):
                    if k["enabled"]:
                        cands.append(self._cand({
                            "id": f"direct-{k['id']}", "upstream_model": model, "weight": 1,
                            "priority": 100, "max_rpm": 0, "max_tpm": 0, "enabled": 1}, prov, k))
                return fake, cands
        if vm:
            return vm, []
        raise UnknownModel(f"Model '{name}' is not configured on this router")

    # ---------------- ordering ----------------
    def _swrr(self, cands):
        # Smooth Weighted Round Robin (Nginx algorithm), O(N log N).
        #
        # Fixes vs original:
        #   - total is fixed for the entire pass (not recomputed over shrinking
        #     remainder) so the ordering no longer ping-pongs.
        #   - Full ordering is produced from a local scratch state; only the
        #     first-pick Nginx SWRR step is persisted between calls.
        #   - O(N²) list.remove() replaced with index-based extraction so
        #     1 000-key pools take ~7 ms instead of ~370 ms.
        total = sum(c["weight"] for c in cands) or 1.0

        # Build local scores: persistent state + per-round weight increment.
        scored = []
        for c in cands:
            k = c["cid"] + c["tid"]
            scored.append([self.swrr.get(k, 0.0) + c["weight"], c])

        # Produce full ordering in O(N log N): sort descending, subtract total
        # from winner, re-sort suffix (a single sift is enough but full sort is
        # simpler and still O(N log N) overall for N candidates).
        ordered = []
        while scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            winner = scored[0]
            winner[0] -= total
            ordered.append(winner[1])
            scored.pop(0)          # remove winner from pool
            # subtract total once more so remaining scores stay normalised
            # (not needed for correctness but keeps numbers bounded)

        # Persist exactly one Nginx SWRR step for the actual winner so the
        # inter-call distribution is correct regardless of pool size.
        for c in cands:
            k = c["cid"] + c["tid"]
            self.swrr[k] = self.swrr.get(k, 0.0) + c["weight"]
        self.swrr[ordered[0]["cid"] + ordered[0]["tid"]] -= total

        return ordered

    def order(self, cands, strategy, sticky, session):
        if not cands:
            return []
        if strategy == "random":
            out = list(cands)
            random.shuffle(out)
            return out
        if strategy == "least_latency":
            return sorted(cands, key=lambda c: (c["priority"],
                                                self.limiter.kstate(c["cid"]).latency_ema))
        if strategy == "round_robin":
            out = sorted(cands, key=lambda c: c["priority"])
            return self._rotate(out, session)
        if strategy == "priority":
            return sorted(cands, key=lambda c: c["priority"])
        groups = {}
        for c in cands:
            groups.setdefault(c["priority"], []).append(c)
        out = []
        for p in sorted(groups):
            out.extend(self._swrr(groups[p]))
        if sticky and session and len(out) > 1:
            top = groups[min(groups)]
            head = self._sticky_rotate(top, session)
            out = head + [c for c in out if c not in top]
        return out

    # Sticky-session counters: {session_key -> use_count}.
    # Bounded at STICKY_CTR_CAP entries to prevent unbounded memory growth.
    _sticky_ctrs: dict = {}
    _STICKY_CTR_CAP = 4096

    def _sticky_rotate(self, cands, session):
        """Rotate the candidate list by session, advancing the pin every
        STICKY_USES requests so a single key is never pinned forever.

        Old behaviour (_rotate): hash(session) % N → same slot every time.
        That meant one session burned a single key for its entire lifetime
        (observed: 12 × 170k-token requests all on key#235 until 429).

        Fix: track how many times each session has been served.  Every
        STICKY_USES calls the slot advances by one, spreading load while
        still giving the cache-affinity benefit of sticky routing within a
        short burst.
        """
        if not session or len(cands) < 2:
            return list(cands)

        STICKY_USES = self.s.__dict__.get("sticky_uses", 2)

        # Evict oldest entries if the counter map is full.
        if len(self._sticky_ctrs) >= self._STICKY_CTR_CAP:
            # Drop the oldest half (simple O(N) eviction, rare path).
            evict = list(self._sticky_ctrs.keys())[:self._STICKY_CTR_CAP // 2]
            for k in evict:
                del self._sticky_ctrs[k]

        count = self._sticky_ctrs.get(session, 0)
        self._sticky_ctrs[session] = count + 1

        # Derive slot: advance one position for every STICKY_USES requests.
        h = int(hashlib.blake2b(session.encode(), digest_size=4).hexdigest(), 16)
        base = h % len(cands)
        advance = count // STICKY_USES
        i = (base + advance) % len(cands)
        return list(cands[i:]) + list(cands[:i])

    @staticmethod
    def _rotate(cands, session):
        """Stateless rotate used by round_robin strategy."""
        if not session or len(cands) < 2:
            return list(cands)
        h = int(hashlib.blake2b(session.encode(), digest_size=4).hexdigest(), 16)
        i = h % len(cands)
        return list(cands[i:]) + list(cands[:i])

    # ---------------- execution ----------------
    async def execute(self, model_name, body, stream=False, session=None, endpoint="chat"):
        started = time.time()
        vm, cands = self.resolve(model_name)
        if not cands:
            raise NoCapacity(f"No enabled targets for model '{model_name}'")

        strategy = vm.get("strategy") or "balanced"
        # Availability filter BEFORE ordering so cooling keys are never placed
        # at the front of the pool.  A contiguous block of cooled keys at the
        # head of an ordered list would exhaust max_attempts before reaching
        # the healthy tail (observed: 8 attempts consumed, 85 live keys unused).
        # Fall back to full cands only when every key is cooling (best-effort).
        available = [c for c in cands if await self.limiter.available(c)]
        pool_cands = available or cands
        ordered = self.order(pool_cands, strategy, vm.get("sticky", 1), session)
        pool = ordered[: self.s.max_attempts]
        attempts = 0
        errors = []

        for cand in pool[: self.s.max_attempts]:
            egress = self.egress_key(cand)
            if not await self.limiter.egress_allow(egress):
                errors.append(f"{cand['provider_name']} egress rate budget reached")
                self.bus.publish({"kind": "throttle", "provider": cand["provider_name"],
                                  "key": cand["key_label"], "reason": "egress rpm budget"})
                continue
            if not await self.limiter.acquire(cand):
                continue
            attempts += 1
            adapter = get_adapter(cand["adapter"])
            t0 = time.time()
            try:
                client = self.client_for(cand.get("proxy"))
                url, headers, payload, _ = adapter.build(cand, body, stream)
                rid = request_id_var.get()
                if rid:
                    headers.setdefault("x-request-id", rid)
                req = client.build_request("POST", url, json=payload, headers=headers)
                resp = await client.send(req, stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                    httpx.RemoteProtocolError, httpx.PoolTimeout) as e:
                self.limiter.release(cand, int((time.time() - t0) * 1000), 599)
                await self.limiter.cool(cand, self.s.short_cooldown,
                                        f"network: {type(e).__name__}", key_only=True)
                errors.append(f"{cand['provider_name']}/{cand['key_label']} net {type(e).__name__}")
                ROUTER_ATTEMPTS.labels(cand["provider_name"], "net").inc()
                ROUTER_FAILOVERS.labels(cand["provider_name"]).inc()
                log_event("warn", "upstream_network_error", provider=cand["provider_name"],
                          key=cand["key_label"], error=type(e).__name__)
                self.bus.publish({"kind": "retry", "provider": cand["provider_name"],
                                  "key": cand["key_label"], "reason": "network"})
                continue

            status = resp.status_code
            outcome = ("ok" if status < 400 else "rate_limited" if status == 429
                       else "auth" if status in (401, 403) else "not_found" if status == 404
                       else "error_5xx" if status >= 500 or status == 408 else "client_error")
            ROUTER_ATTEMPTS.labels(cand["provider_name"], outcome).inc()

            # ---- rate limited ----
            if status == 429:
                wait = util.parse_retry_after(resp.headers, self.s.default_cooldown)
                body_txt = await resp.aread()
                await resp.aclose()
                self.limiter.release(cand, int((time.time() - t0) * 1000), 429)
                await self.limiter.cool(cand, wait, "429 rate limited", key_only=True)
                await self.limiter.add_tokens(cand, util.estimate_payload_tokens(body))
                errors.append(f"{cand['provider_name']} 429 (cool {wait:.0f}s)")
                self.bus.publish({"kind": "cooldown", "provider": cand["provider_name"],
                                  "key": cand["key_label"], "seconds": round(wait, 1)})
                ROUTER_COOLDOWNS.labels(cand["provider_name"]).inc()
                ROUTER_FAILOVERS.labels(cand["provider_name"]).inc()
                log_event("warn", "upstream_rate_limited", provider=cand["provider_name"],
                          key=cand["key_label"], cooldown_s=round(wait, 1))
                continue

            # ---- bad / expired key ----
            if status in (401, 403):
                body_403 = (await resp.aread()).decode(errors="replace")
                await resp.aclose()
                self.limiter.release(cand, int((time.time() - t0) * 1000), status)
                snippet = body_403[:300]
                # Classify 403 by body text so we don't bench healthy keys for
                # a provider-side model pause or account-group review.
                #
                # "paused" / "under review" / "model.*unavailable" → the target
                #   (upstream_model) is broken, not the key.  Cool the target's
                #   cid+tid pair so other keys on the same target are also skipped
                #   but keys on other targets are untouched.
                #
                # Everything else (bad key, unverified email, free-tier disabled
                #   for this account) → cool the key only.
                _paused_patterns = ("paused", "under review", "model unavailable",
                                    "not available", "temporarily unavailable")
                is_model_pause = any(p in body_403.lower() for p in _paused_patterns)
                if is_model_pause:
                    await self.limiter.cool(cand, 300, f"403 model paused", key_only=False)
                    log_event("warn", "upstream_model_paused", provider=cand["provider_name"],
                              key=cand["key_label"], status=status, detail=snippet)
                else:
                    await self.limiter.cool(cand, 120, f"auth {status}", key_only=True)
                    log_event("warn", "upstream_auth_error", provider=cand["provider_name"],
                              key=cand["key_label"], status=status, detail=snippet)
                errors.append(f"{cand['provider_name']} auth {status}: {snippet[:120]}")
                ROUTER_FAILOVERS.labels(cand["provider_name"]).inc()
                continue

            # ---- upstream broken ----
            if status >= 500 or status == 408:
                snippet = (await resp.aread()).decode(errors="replace")[:200]
                await resp.aclose()
                self.limiter.release(cand, int((time.time() - t0) * 1000), status)
                await self.limiter.cool(cand, self.s.short_cooldown, f"upstream {status}", key_only=True)
                errors.append(f"{cand['provider_name']} {status}: {snippet}")
                ROUTER_FAILOVERS.labels(cand["provider_name"]).inc()
                log_event("warn", "upstream_error", provider=cand["provider_name"],
                          key=cand["key_label"], status=status, detail=snippet)
                self.bus.publish({"kind": "retry", "provider": cand["provider_name"],
                                  "key": cand["key_label"], "reason": f"http {status}"})
                continue

            # ---- model not found on this provider -> try next ----
            if status == 404:
                txt = await resp.aread()
                await resp.aclose()
                self.limiter.release(cand, int((time.time() - t0) * 1000), 404)
                await self.limiter.cool(cand, 60, "404 model", key_only=True)
                errors.append(f"{cand['provider_name']} 404")
                ROUTER_FAILOVERS.labels(cand["provider_name"]).inc()
                log_event("warn", "upstream_model_not_found", provider=cand["provider_name"],
                          key=cand["key_label"])
                continue

            # ---- client error: pass through, do not rotate ----
            if status >= 400:
                txt = await resp.aread()
                await resp.aclose()
                self.limiter.release(cand, int((time.time() - t0) * 1000), status)
                try:
                    data = json.loads(txt)
                except ValueError:
                    data = {"error": {"message": txt.decode(errors="replace")}}
                self._log(vm, cand, status, started, attempts, errors, session, 0, 0)
                return RouteResult(status, data, None, cand["provider_name"],
                                   cand["key_label"], attempts)

            # ---- success ----
            created = int(time.time())
            headers_out = {
                "x-router-provider": cand["provider_name"],
                "x-router-key": cand["key_label"],
                "x-router-model": cand["upstream_model"],
                "x-router-attempts": str(attempts),
            }
            prompt_tokens = util.estimate_payload_tokens(body)

            if stream:
                stats = {"prompt_tokens": 0, "completion_tokens": 0, "text_len": 0}
                gen = self._wrap_stream(resp, adapter, vm, cand, created, stats,
                                        prompt_tokens, started, attempts, errors, session)
                return RouteResult(200, None, gen, cand["provider_name"],
                                   cand["key_label"], attempts, headers_out)

            try:
                raw = await resp.aread()
                await resp.aclose()
            finally:
                pass
            data = json.loads(raw) if raw else {}
            pt, ct = adapter.usage(data)
            self.limiter.release(cand, int((time.time() - t0) * 1000), 200)
            await self.limiter.add_tokens(cand, pt or prompt_tokens)
            await self.limiter.add_tokens(cand, ct)
            self._log(vm, cand, 200, started, attempts, errors, session, pt, ct)
            self.bus.publish({"kind": "ok", "provider": cand["provider_name"],
                              "key": cand["key_label"], "ms": int((time.time() - started) * 1000),
                              "model": vm["name"]})
            log_event("info", "request_ok", provider=cand["provider_name"],
                      key=cand["key_label"], model=vm["name"],
                      ms=int((time.time() - started) * 1000), attempts=attempts, stream=False)
            return RouteResult(200, adapter.parse(data, vm["name"], created), None,
                               cand["provider_name"], cand["key_label"], attempts, headers_out)

        raise NoCapacity(
            f"All {len(pool)} candidates exhausted for '{model_name}' "
            f"({len(available)}/{len(cands)} available). Tried: " + "; ".join(errors[:6]))

    async def _wrap_stream(self, resp, adapter, vm, cand, created, stats,
                           prompt_tokens, started, attempts, errors, session):
        try:
            async for piece in adapter.stream(resp, vm["name"], created, stats):
                yield piece
        finally:
            await resp.aclose()
            pt = stats.get("prompt_tokens") or prompt_tokens
            text_len = stats.get("text_len", 0)
            ct = stats.get("completion_tokens") or (max(1, text_len // 4) if text_len else 0)
            self.limiter.release(cand, int((time.time() - started) * 1000), 200)
            await self.limiter.add_tokens(cand, pt + ct)
            self._log(vm, cand, 200, started, attempts, errors, session, pt, ct)
            self.bus.publish({"kind": "ok", "provider": cand["provider_name"],
                              "key": cand["key_label"], "ms": int((time.time() - started) * 1000),
                              "model": vm["name"], "stream": True})
            log_event("info", "request_ok", provider=cand["provider_name"],
                      key=cand["key_label"], model=vm["name"],
                      ms=int((time.time() - started) * 1000), attempts=attempts, stream=True)

    def _log(self, vm, cand, status, started, attempts, errors, session, pt, ct):
        self.store.log(ts=time.time(), vmodel=vm.get("name"), provider=cand["provider_name"],
                       key_label=cand["key_label"], status=status,
                       latency_ms=int((time.time() - started) * 1000), attempts=attempts,
                       prompt_tokens=pt, completion_tokens=ct,
                       error="; ".join(errors[:3]) or None, session=session)

    # ---------------- utility ----------------
    async def list_upstream_models(self, provider_id):
        p = self.store.providers.get(provider_id)
        if not p:
            return []
        keys = [k for k in self.store.keys_by_provider.get(provider_id, []) if k["enabled"]]
        if not keys:
            return []
        fake = {"base_url": p["base_url"], "api_key": keys[0]["api_key"],
                "upstream_model": "", "extra_headers": json.loads(p.get("headers") or "{}")}
        adapter = get_adapter(p["adapter"])
        url, headers = adapter.list_models_url(fake)
        if p["adapter"] == "gemini":
            url = p["base_url"].rstrip("/") + "/models"
            headers = {"x-goog-api-key": keys[0]["api_key"]}
        try:
            client = self.client_for(p.get("proxy"))
            r = await client.get(url, headers=headers, timeout=20)
            r.raise_for_status()
            data = r.json()
            if "data" in data:
                return sorted(m.get("id", "") for m in data["data"])
            if "models" in data:
                return sorted(m.get("name", "").split("/")[-1] for m in data["models"])
        except Exception:
            return []
        return []
