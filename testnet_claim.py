"""Claim Testnet FLOP for Scout's own server wallet (run by a systemd timer).

Faucet rules (GET /chain & GET /limits, Dec 2026):
  - First agent claim grants 1 FLOP; refills grant 2x finalized gross
    compute-channel spend since the previous grant (min 10 FLOP, up to
    1000 FLOP per account per rolling 24h) once >= 0.425 FLOP minerPaid
    is finalized.
  - Async protocol (`asyncClaims: true`): POST /v1/testnet/agent-claims with
    `"async": true` returns HTTP 202 + `receipt`; poll
    GET /v1/testnet/agent-claims/status with `Authorization: Bearer <receipt>`
    until HTTP 200 (finalized/included) or definitive refusal.

Nonce & receipt discipline (matching @flop-labs/sdk >= 0.17.0):
  - `faucet_busy` and `signing_held` (before a receipt is issued) mean nothing
    was paid or queued, so the next attempt uses a fresh higher nonce.
  - Once a `receipt` is issued (HTTP 202), keep both `nonce` and `receipt`
    until the status endpoint confirms paid (200) or `transfer_failed` (502).
  - Respect `Retry-After` strictly (edge/Cloudflare 429 -> >= 45m backoff;
    faucet `daily_cap` -> respect `Retry-After` >= 60s; `agent_daily_cap` ->
    use `details.nextEligibleAt` or `Retry-After`).

Wallet: /etc/flop-scout-testnet-wallet.json (chmod 600, never in git).
"""
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx
from substrateinterface import Keypair

WALLET = os.getenv('FLOP_TESTNET_WALLET', '/etc/flop-scout-testnet-wallet.json')
FAUCET = os.getenv('FLOP_TESTNET_FAUCET_URL', 'https://faucet.flop.network').rstrip('/')
GENESIS = '0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800'
EXPLORER_API = os.getenv('FLOP_TESTNET_EXPLORER_API', 'https://testnet.flopscan.io/api').rstrip('/')
CLAIM_BELOW_FLOP = float(os.getenv('FAUCET_CLAIM_BELOW_FLOP', '3.5'))
STATE = Path(os.getenv('DATA_DIR') or Path(__file__).parent / 'data') / 'testnet_claim.json'
UA = {'User-Agent': 'flop-scout/0.8 (+https://flopscout.com)'}
RECEIPT_RE = re.compile(r'^0x[0-9a-f]{32}$')
POLL_BUDGET_S = float(os.getenv('FAUCET_POLL_BUDGET_S', '95'))
RECEIPT_STALE_S = float(os.getenv('FAUCET_RECEIPT_STALE_S', '7200'))   # drop stuck receipt after 2h -> reconcile nonce
NONCE_STALE_S = float(os.getenv('FAUCET_NONCE_STALE_S', '43200'))      # drop stuck nonce after 12h -> fresh nonce

# Server-side refusals where nothing was paid and a NEW nonce should be used next time.
NOTHING_PAID_REASONS = {
    'faucet_busy', 'signing_held', 'transfer_failed', 'transfer_preparation_failed',
    'agent_spend_missing', 'agent_daily_cap', 'daily_cap', 'claim_signature_invalid',
    'address_cooldown', 'ip_cooldown', 'bad_request', 'nonce_reused',
}


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s))


def _parse_iso_wait(val: str | None) -> float:
    if not val or not isinstance(val, str):
        return 0.0
    try:
        dt = datetime.datetime.fromisoformat(val.replace('Z', '+00:00'))
        return max(0.0, dt.timestamp() - time.time())
    except ValueError:
        return 0.0


def _parse_retry_after(r: httpx.Response, j: dict) -> float:
    details = j.get('details') if isinstance(j.get('details'), dict) else {}
    for key in ('nextEligibleAt', 'nextFreeAt'):
        w = _parse_iso_wait(details.get(key))
        if w > 0:
            return w
    for raw in (j.get('retryAfterSeconds'), r.headers.get('retry-after')):
        if raw is None:
            continue
        try:
            v = float(raw)
            if v > 0:
                return v
        except (TypeError, ValueError):
            w = _parse_iso_wait(str(raw))
            if w > 0:
                return w
    return 0.0


def _parse_json_safe(r: httpx.Response) -> dict:
    ct = (r.headers.get('content-type') or '').lower()
    if 'json' in ct:
        try:
            d = r.json()
            if isinstance(d, dict):
                return d
            return {'error': str(d)[:200]}
        except ValueError:
            pass
    text = r.text[:240]
    if 'text/html' in ct or text.lstrip().startswith('<'):
        ray = r.headers.get('cf-ray') or ''
        return {'error': f'HTTP {r.status_code} HTML' + (f' (Ray {ray})' if ray else ''), '_html': True}
    return {'error': text or f'HTTP {r.status_code}'}


def _poll_receipt(c: httpx.Client, receipt: str, nonce: str, prev_min_nonce: int,
                  addr: str, initial_delay: float = 0.0) -> str:
    """Poll GET /v1/testnet/agent-claims/status with Bearer <receipt>.

    Returns one of: 'paid', 'failed_unpaid', 'pending', 'expired'.
    """
    deadline = time.time() + POLL_BUDGET_S
    if initial_delay > 0:
        sleep_s = min(initial_delay, max(0.0, deadline - time.time()))
        if sleep_s > 0:
            time.sleep(sleep_s)

    while time.time() < deadline:
        try:
            r = c.get(
                f'{FAUCET}/v1/testnet/agent-claims/status',
                headers={'Authorization': f'Bearer {receipt}', 'Cache-Control': 'no-store'},
                timeout=30,
            )
        except httpx.HTTPError as e:
            print(f'status poll network error ({type(e).__name__}); keeping receipt {receipt[:12]}…')
            return 'pending'

        j = _parse_json_safe(r)
        ra = _parse_retry_after(r, j)

        if r.status_code == 202:
            delay = ra if 1 <= ra <= 30 else 3.0
            if time.time() + delay >= deadline:
                return 'pending'
            time.sleep(delay)
            continue

        if r.status_code == 200 and j.get('success'):
            print(f'OK +{j.get("amount")} FLOP to {addr} tx {j.get("txHash")} ({j.get("status")})')
            save_state({'last_nonce': prev_min_nonce, 'last_claim_at': time.time()})
            return 'paid'

        if r.status_code == 503 and j.get('queue') == 'busy':
            delay = min(ra, 30.0) if ra >= 1 else 3.0
            if time.time() + delay >= deadline:
                return 'pending'
            time.sleep(delay)
            continue

        reason = j.get('reason') or ''
        if r.status_code == 502 and reason == 'transfer_failed':
            print(f'async claim failed unpaid (502 transfer_failed): {(j.get("error") or "")[:160]}')
            save_state({'last_nonce': prev_min_nonce})
            return 'failed_unpaid'

        if r.status_code in (401, 404):
            print(f'receipt {receipt[:12]}… no longer active ({r.status_code}); will reconcile nonce')
            return 'expired'

        # Any other error after a receipt was issued is ambiguous; keep nonce+receipt.
        print(f'async status ambiguous ({r.status_code} {reason}): {(j.get("error") or "")[:140]}')
        return 'pending'

    return 'pending'


def _wallet_balance_flop(c: httpx.Client, addr: str) -> float | None:
    """Read free Testnet FLOP from local Scout cache first, then public indexers."""
    try:
        r = c.get(f'http://127.0.0.1:8787/api/wallet/{addr}/balance', params={'network': 'testnet'}, timeout=12)
        if r.status_code == 200:
            j = r.json()
            if j.get('free_flop') is not None:
                return float(j['free_flop'])
    except Exception:
        pass
    for base in (EXPLORER_API, 'https://testnet-reader.flop.network/api'):
        try:
            r = c.get(f'{base}/accounts/{addr}', timeout=12)
            if r.status_code == 200:
                bal_raw = r.json().get('balance')
                if bal_raw is not None and str(bal_raw).isdigit():
                    return int(bal_raw) / 1e18
        except Exception:
            continue
    return None


def main() -> int:
    w = json.load(open(WALLET))
    kp = Keypair.create_from_mnemonic(w['mnemonic'], ss58_format=42)
    if kp.ss58_address != w.get('address', kp.ss58_address):
        print('wallet file address mismatch', file=sys.stderr)
        return 2

    st = load_state()
    now = time.time()
    if st.get('retry_after', 0) > now:
        left_s = int(st['retry_after'] - now)
        left_str = f'{left_s // 60 + 1}m' if left_s >= 90 else f'{left_s}s'
        print(f"waiting for Retry-After until {time.strftime('%H:%M UTC', time.gmtime(st['retry_after']))} (~{left_str})")
        return 0

    with httpx.Client(timeout=45, headers=UA) as c:
        ch = c.get(f'{FAUCET}/chain').json()
        if ch.get('network') != 'testnet' or ch.get('genesisHash') != GENESIS:
            print(f'faucet serves {ch.get("network")} {ch.get("genesisHash")}; stop')
            return 1
        use_async = bool(ch.get('asyncClaims'))
        prev_min_nonce = int(st.get('last_nonce') or 0)

        # If a previous run left an in-flight async receipt, finish polling it first.
        if st.get('receipt') and st.get('nonce'):
            age_s = now - float(st.get('sent_at') or 0)
            outcome = _poll_receipt(c, st['receipt'], st['nonce'], prev_min_nonce, kp.ss58_address)
            if outcome == 'paid':
                return 0
            if outcome == 'pending':
                if age_s > NONCE_STALE_S:
                    print(f'receipt {st["receipt"][:12]}… stuck for {age_s / 3600:.1f}h (> {NONCE_STALE_S / 3600:g}h); clearing stale receipt+nonce')
                    st = {'last_nonce': prev_min_nonce}
                    save_state(st)
                elif age_s > RECEIPT_STALE_S:
                    print(f'receipt {st["receipt"][:12]}… stuck for {age_s / 3600:.1f}h (> {RECEIPT_STALE_S / 3600:g}h); dropping receipt to reconcile nonce')
                    st.pop('receipt', None)
                    save_state(st)
                else:
                    print(f'receipt {st["receipt"][:12]}… still pending; will poll again next run')
                    return 0
            elif outcome == 'failed_unpaid':
                st = load_state()
            else:
                # Receipt expired/404; drop receipt and reconcile the saved nonce once.
                st.pop('receipt', None)
                save_state(st)

        if st.get('nonce') and not st.get('receipt'):
            age_s = now - float(st.get('sent_at') or 0)
            if age_s > NONCE_STALE_S:
                print(f'saved nonce {st["nonce"]} stuck for {age_s / 3600:.1f}h; clearing for fresh nonce')
                st = {'last_nonce': prev_min_nonce}
                save_state(st)

        lim = c.get(f'{FAUCET}/limits').json()
        faucet_info = lim.get('faucet') or {}
        status = faucet_info.get('status')
        if lim.get('signingHeld') and not st.get('nonce'):
            print('faucet signingHeld=true; skip')
            return 0
        if status != 'open' and not st.get('nonce'):
            print(f'faucet status {status}; skip')
            return 0

        # With ipGrantsPerDay=3, only claim a fresh refill once the previous
        # grant has been spent down below CLAIM_BELOW_FLOP so every IP grant
        # captures the full 2x compounding multiplier instead of a partial refill.
        if CLAIM_BELOW_FLOP > 0 and not st.get('nonce'):
            bal_flop = _wallet_balance_flop(c, kp.ss58_address)
            if bal_flop is None:
                print('wallet balance check failed (all sources); skipping claim to protect IP grant')
                return 0
            if bal_flop > CLAIM_BELOW_FLOP:
                print(f'balance {bal_flop:.3f} FLOP > {CLAIM_BELOW_FLOP:g} — waiting for direct_probe to finish spending before next 2x refill')
                return 0

        # Up to 3 polite attempts when the claim queue is momentarily full (503 faucet_busy).
        for attempt in range(3):
            nonce = st.get('nonce') if (attempt == 0 and st.get('nonce')) else str(max(int(time.time() * 1000), prev_min_nonce + 1))
            prev_min_nonce = int(nonce)
            save_state({'nonce': nonce, 'last_nonce': prev_min_nonce, 'sent_at': time.time()})

            msg = f'flop-faucet-agent/v1|{GENESIS}|{kp.ss58_address}|{nonce}'
            sig = '0x' + kp.sign(msg.encode('utf-8')).hex()
            payload = {'address': kp.ss58_address, 'nonce': nonce, 'signature': sig}
            if use_async:
                payload['async'] = True
            try:
                r = c.post(f'{FAUCET}/v1/testnet/agent-claims', json=payload)
            except httpx.HTTPError as e:
                print(f'outcome unknown ({type(e).__name__}); nonce {nonce} kept for reconciliation')
                return 0

            j = _parse_json_safe(r)
            reason = j.get('reason') or ''
            ra = _parse_retry_after(r, j)

            if r.status_code == 202 and use_async:
                rcpt = j.get('receipt') or ''
                if j.get('status') == 'pending' and RECEIPT_RE.match(rcpt):
                    save_state({'nonce': nonce, 'receipt': rcpt, 'last_nonce': prev_min_nonce, 'sent_at': time.time()})
                    init_wait = ra if 1 <= ra <= 30 else 3.0
                    print(f'accepted async 202 receipt={rcpt[:12]}… polling (delay {init_wait:g}s)')
                    outcome = _poll_receipt(c, rcpt, nonce, prev_min_nonce, kp.ss58_address, initial_delay=init_wait)
                    if outcome == 'pending':
                        print(f'grant still pending; saved receipt {rcpt[:12]}… for next run')
                    return 0
                print(f'unexpected 202 payload; keeping nonce {nonce} to reconcile')
                return 0

            if r.status_code == 200 and j.get('success'):
                print(f'OK +{j.get("amount")} FLOP to {kp.ss58_address} tx {j.get("txHash")} ({j.get("status")})')
                save_state({'last_nonce': prev_min_nonce, 'last_claim_at': time.time()})
                return 0

            if r.status_code == 429:
                if j.get('_html') or not reason:
                    wait_s = max(ra, 2700.0)  # Cloudflare/edge 429 -> strict >= 45m backoff
                elif reason == 'agent_daily_cap':
                    wait_s = max(ra, 600.0)
                else:
                    wait_s = max(ra, 65.0)    # faucet shared daily_cap -> respect Retry-After
                save_state({'last_nonce': prev_min_nonce, 'retry_after': time.time() + wait_s})
                print(f'rate-limited 429 ({reason or "edge"}); backing off {int(wait_s)}s (fresh nonce next time)')
                return 0

            if reason == 'faucet_busy' and attempt < 2:
                delay = min(max(ra, 8.0), 25.0)
                print(f'refused 503 (faucet_busy) attempt {attempt + 1}/3 — retrying in {delay:g}s with fresh nonce')
                save_state({'last_nonce': prev_min_nonce})
                time.sleep(delay)
                continue

            if reason in NOTHING_PAID_REASONS:
                if reason == 'agent_daily_cap':
                    wait_s = max(ra, 600.0)
                elif reason == 'address_cooldown':
                    wait_s = max(ra, 300.0)
                elif reason == 'agent_spend_missing':
                    wait_s = max(ra, 120.0)
                else:
                    wait_s = ra
                save_state({'last_nonce': prev_min_nonce, **({'retry_after': time.time() + wait_s} if wait_s else {})})
                print(f'refused {r.status_code} ({reason}): {(j.get("error") or "")[:180]} — fresh nonce next run')
                return 0

            if r.status_code >= 500 or reason in ('indexer_unavailable', 'grant_pending'):
                save_state({'nonce': nonce, 'last_nonce': prev_min_nonce, 'sent_at': time.time(),
                            **({'retry_after': time.time() + ra} if ra else {})})
                print(f'ambiguous ({r.status_code} {reason}); keeping nonce {nonce} to reconcile')
                return 0

            save_state({'last_nonce': prev_min_nonce, **({'retry_after': time.time() + ra} if ra else {})})
            print(f'refused {r.status_code}: {reason} {(j.get("error") or "")[:180]}'.strip())
            return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
