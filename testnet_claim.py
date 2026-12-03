"""Claim Testnet FLOP for Scout's own server wallet (run by a systemd timer).

Faucet rules (GET /limits, Dec 2026): a wallet's first agent claim grants 1
FLOP; later refills grant 10 FLOP once the previous grant was spent on
inference (`rolloverRequiresSpend`), at most 10 FLOP per rolling 24h. Scout's
direct sessions (direct_probe.py) burn the full daily grant across diverse
miners so the next 10 FLOP refill unlocks every day.

Nonce discipline (matching @flop-labs/cli >= 0.10.5):
  - `faucet_busy` and `signing_held` mean nothing was paid or queued (and an
    unsigned grant withdrawn from the queue may have consumed its nonce), so
    the next run MUST use a fresh higher nonce.
  - Only genuinely in-flight / unknown outcomes (`grant_pending`, network
    timeout, generic 5xx without `faucet_busy`) keep the SAME nonce so the
    faucet reconciles without paying twice.
  - Any `Retry-After` header (including Cloudflare's 429 rate-limit) is saved
    and respected strictly, with a minimum 45-min pause on HTTP 429.

Wallet: /etc/flop-scout-testnet-wallet.json (chmod 600, never in git).
"""
import json
import os
import sys
import time
from pathlib import Path

import httpx
from substrateinterface import Keypair

WALLET = os.getenv('FLOP_TESTNET_WALLET', '/etc/flop-scout-testnet-wallet.json')
FAUCET = os.getenv('FLOP_TESTNET_FAUCET_URL', 'https://faucet.flop.network').rstrip('/')
GENESIS = '0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800'
STATE = Path(os.getenv('DATA_DIR') or Path(__file__).parent / 'data') / 'testnet_claim.json'
UA = {'User-Agent': 'flop-scout/0.8 (+https://flopscout.com)'}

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


def _parse_retry_after(r: httpx.Response, j: dict) -> float:
    for raw in (j.get('retryAfterSeconds'), r.headers.get('retry-after')):
        if raw is None:
            continue
        try:
            v = float(raw)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    return 0.0


def main() -> int:
    w = json.load(open(WALLET))
    kp = Keypair.create_from_mnemonic(w['mnemonic'], ss58_format=42)
    if kp.ss58_address != w.get('address', kp.ss58_address):
        print('wallet file address mismatch', file=sys.stderr)
        return 2

    st = load_state()
    now = time.time()
    if st.get('retry_after', 0) > now:
        left_m = int((st['retry_after'] - now) / 60) + 1
        print(f"waiting for Retry-After until {time.strftime('%H:%M UTC', time.gmtime(st['retry_after']))} (~{left_m}m)")
        return 0

    with httpx.Client(timeout=45, headers=UA) as c:
        ch = c.get(f'{FAUCET}/chain').json()
        if ch.get('network') != 'testnet' or ch.get('genesisHash') != GENESIS:
            print(f'faucet serves {ch.get("network")} {ch.get("genesisHash")}; stop')
            return 1

        lim = c.get(f'{FAUCET}/limits').json()
        faucet_info = lim.get('faucet') or {}
        status = faucet_info.get('status')
        if lim.get('signingHeld') and not st.get('nonce'):
            print('faucet signingHeld=true; skip')
            return 0
        if status != 'open' and not st.get('nonce'):
            print(f'faucet status {status}; skip')
            return 0

        # Up to 2 polite attempts when the claim queue is momentarily full (503 faucet_busy).
        # Any 429, daily cap, success or ambiguous 5xx exits immediately.
        prev_min_nonce = int(st.get('last_nonce') or 0)
        for attempt in range(2):
            nonce = st.get('nonce') if (attempt == 0 and st.get('nonce')) else str(max(int(time.time() * 1000), prev_min_nonce + 1))
            prev_min_nonce = int(nonce)
            save_state({'nonce': nonce, 'last_nonce': prev_min_nonce, 'sent_at': time.time()})

            msg = f'flop-faucet-agent/v1|{GENESIS}|{kp.ss58_address}|{nonce}'
            sig = '0x' + kp.sign(msg.encode('utf-8')).hex()
            try:
                r = c.post(f'{FAUCET}/v1/testnet/agent-claims',
                           json={'address': kp.ss58_address, 'nonce': nonce, 'signature': sig})
            except httpx.HTTPError as e:
                print(f'outcome unknown ({type(e).__name__}); nonce {nonce} kept for reconciliation')
                return 0

            try:
                j = r.json() if 'json' in (r.headers.get('content-type') or '') else {'error': f'HTTP {r.status_code}'}
            except ValueError:
                j = {'error': r.text[:200]}

            reason = j.get('reason') or ''
            ra = _parse_retry_after(r, j)

            if r.status_code < 300 and j.get('success'):
                print(f'OK +{j.get("amount")} FLOP to {kp.ss58_address} tx {j.get("txHash")} ({j.get("status")})')
                save_state({'last_nonce': prev_min_nonce, 'last_claim_at': time.time()})
                return 0

            if r.status_code == 429:
                wait_s = max(ra, 2700.0)  # respect edge/faucet 429 strictly (>= 45m)
                save_state({'last_nonce': prev_min_nonce, 'retry_after': time.time() + wait_s})
                print(f'rate-limited 429 ({reason or "edge"}); backing off {int(wait_s // 60)}m (fresh nonce next time)')
                return 0

            if reason == 'faucet_busy' and attempt == 0:
                print(f'refused 503 (faucet_busy) attempt 1/2 — retrying once in 10s with fresh nonce')
                save_state({'last_nonce': prev_min_nonce})
                time.sleep(10)
                continue

            if reason in NOTHING_PAID_REASONS:
                # Nothing was paid or held -> drop pending nonce so next run signs a fresh one.
                wait_s = max(ra, 1800.0 if reason in ('agent_daily_cap', 'address_cooldown') else 0.0)
                save_state({'last_nonce': prev_min_nonce, **({'retry_after': time.time() + wait_s} if wait_s else {})})
                print(f'refused {r.status_code} ({reason}): {(j.get("error") or "")[:180]} — fresh nonce next run')
                return 0

            if r.status_code >= 500 or reason in ('indexer_unavailable', 'grant_pending'):
                # Genuinely ambiguous -> keep the same nonce to reconcile.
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
