"""Scout's own direct sessions on FLOP Testnet: one verified paid turn to a named miner.

Why direct: the Testnet gateway issues keys only to operators, but any funded
wallet can open a compute channel with a miner whose session endpoint is known.
Endpoints come from public, miner-signed catalogs (DIRECT_PROBE_CATALOGS), e.g.
an independent operator's `/api/pick` + `/api/miners` listing.

What a run does:
  1. checks live fee gates via `/api/pick?flop=<MAX_FLOP>` when the catalog
     provides one (pausing automatically while chain fee spikes push minimum
     escrow above MAX_FLOP), and picks the ready miner Scout has measured least
     recently, skipping recent failures;
  2. runs the official CLI (`flop session run --via auto`) as the separate
     `flopcli` user with Scout's encrypted Testnet keystore, through a fixed
     root-owned wrapper (the only command sudoers allows);
  3. records the outcome in log.db `direct_probes`, reconciles channel status
     on FLOPScan, and permissionlessly refunds any expired `Open` / `PendingAck`
     channels opened by Scout's wallet (`computeChannel.timeout` / `expireForceOpen`).

Budget: each session costs its whole escrow (cooperative close pays the miner
all of it) plus fees. Caps: DIRECT_PROBE_PER_DAY sessions per rolling 24h,
DIRECT_PROBE_MAX_FLOP escrow per session, and a balance floor so the wallet can
always pay the next session. Nothing here retries a failed session in a loop.

Run:  python direct_probe.py run        (timer, as user flop)
      python direct_probe.py reconcile  (syncs FLOPScan status + refunds expired escrow)
      python direct_probe.py list
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

DATA = Path(os.getenv('DATA_DIR') or Path(__file__).parent / 'data')
DB = DATA / 'log.db'
CLI_HOME = Path(os.getenv('FLOP_CLI_HOME', '/opt/flop-cli'))
WRAPPER = CLI_HOME / 'run-session.sh'
REFUND_WRAPPER = CLI_HOME / 'run-refund.sh'
CLI_USER = os.getenv('FLOP_CLI_USER', 'flopcli')

ADDRESS = os.getenv('SCOUT_TESTNET_ADDRESS', '5E7RcWCsFXe7SC2nVJebJDEy18wXmL3ktY2CFttofbCJJBHS')
RPC = os.getenv('FLOP_TESTNET_RPC_URL', 'https://testnet.flop.network')
GENESIS = '0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800'
EXPLORER_API = 'https://testnet.flopscan.io/api'
CATALOGS = [u.strip().rstrip('/') for u in
            os.getenv('DIRECT_PROBE_CATALOGS', 'https://flop.tensormesh.app').split(',') if u.strip()]
MINER_RELAYS = [u.strip().rstrip('/') for u in
                os.getenv('DIRECT_PROBE_RELAYS', 'https://chat.flop.network').split(',') if u.strip()]
MAILBOX_URL = os.getenv('FLOP_TESTNET_MAILBOX_URL', 'https://mailbox.testnet.flop.network').rstrip('/')
RELAY_PROBE_ESCROW = float(os.getenv('DIRECT_PROBE_RELAY_FLOP', '0.05'))

PER_DAY = int(os.getenv('DIRECT_PROBE_PER_DAY', '10'))
MAX_FLOP = float(os.getenv('DIRECT_PROBE_MAX_FLOP', '4.0'))
FEE_RESERVE = 0.08          # fees per session ~0.012-0.04 FLOP depending on chain fee multiplier
MAX_TOKENS = int(os.getenv('DIRECT_PROBE_MAX_TOKENS', '220'))
FAIL_COOLDOWN_S = 6 * 3600  # a miner that failed is not retried for 6h
TIMEOUT_S = int(os.getenv('DIRECT_PROBE_TIMEOUT_S', '540'))  # open -> turn -> DA -> settle under load

# A factual prompt whose answer can be checked, so a reply is more than "some text".
PROMPT = ('/no_think\nReply with ONLY the integer 17 * 23 (three digits, no words, no steps):')
EXPECT = '391'

UA = {'User-Agent': 'flop-scout/0.8 direct-probe (+https://flopscout.com)'}
HEX64_RE = re.compile(r'^0x[0-9a-fA-F]{64}$')

SCHEMA = '''create table if not exists direct_probes(
    id integer primary key autoincrement,
    ts real, miner text, endpoint text, model text, catalog text,
    escrow_flop real, ok int, error text, reply text, correct int,
    completion_tokens int, finish_reason text, wall_s real,
    channel text, settle_tx text, cooperative int,
    chain_status text, miner_paid_flop real, settle_s real, checked_at real)'''


def db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute(SCHEMA)
    con.execute('create index if not exists direct_probes_ts on direct_probes(ts)')
    return con


def rpc_up(c: httpx.Client) -> bool:
    """The CLI needs the public RPC; when it is down the run is skipped, not blamed on a miner."""
    try:
        r = c.post(RPC, json={'jsonrpc': '2.0', 'id': 1, 'method': 'chain_getBlockHash', 'params': [0]}, timeout=12)
        return r.status_code == 200 and r.json().get('result') == GENESIS
    except Exception:
        return False


# Failures that say nothing about the miner: the chain, the RPC or our wallet.
INFRA_ERRORS = ('WebSocket is not connected', 'Unable to initialize the API', 'disconnected from wss',
                'ECONNREFUSED', 'ETIMEDOUT', 'genesis', 'Insufficient', 'balance', 'nonce', 'Priority is too low')


def balance_flop(c: httpx.Client) -> float:
    """Read free Testnet FLOP via Scout's local RPC balance cache first; fall back to FLOPScan."""
    try:
        r = c.get(f'http://127.0.0.1:8787/api/wallet/{ADDRESS}/balance', params={'network': 'testnet'}, timeout=15)
        if r.status_code == 200:
            j = r.json()
            if j.get('free_flop') is not None:
                return float(j['free_flop'])
    except Exception:
        pass
    for base in (EXPLORER_API, 'https://testnet-reader.flop.network/api'):
        try:
            r = c.get(f'{base}/accounts/{ADDRESS}', timeout=15)
            if r.status_code == 200:
                return int(r.json().get('balance') or 0) / 1e18
        except Exception:
            continue
    raise RuntimeError('all balance sources failed')


def _catalog_min_now(c: httpx.Client, cat: str, budget_flop: float) -> tuple[float | None, dict | None]:
    """Query `/api/pick?flop=<budget>` if the catalog exposes it.

    Returns `(effective_min_flop, suggested_pick)`. When chain fees spike and
    the operator refuses sessions below e.g. 10-12 FLOP, `effective_min_flop`
    exceeds `budget_flop` so the caller pauses cleanly instead of opening an
    under-funded channel that will never be acked/settled.
    """
    try:
        r = c.get(f'{cat}/api/pick', params={'flop': f'{budget_flop:g}'}, timeout=15)
        if r.status_code == 404:
            return None, None
        j = r.json()
    except Exception:
        return None, None
    if not isinstance(j, dict):
        return None, None
    if j.get('error') or j.get('min_flop_now') is not None:
        mn = float(j.get('min_flop_now') or 999999)
        mult = j.get('fee_multiplier')
        print(f"catalog {cat} fee gate: min_flop_now={mn:g}"
              + (f" (fee_multiplier={mult:.2f}x)" if isinstance(mult, (int, float)) else '')
              + f" — {j.get('error') or 'above budget'}")
        return mn, None
    if j.get('miner') and str(j.get('endpoint') or '').startswith('https://'):
        mn = float(j.get('min_escrow_flop') or budget_flop)
        return mn, {
            'miner': j['miner'],
            'endpoint': j['endpoint'],
            'model': j.get('model') or 'qwen/qwen3-8b',
            'ready': True,
            'minEscrowFlop': mn,
            'catalog': cat,
            'picked': True,
        }
    return None, None


def candidates(c: httpx.Client, budget_flop: float) -> list[dict]:
    cap = min(MAX_FLOP, budget_flop)
    out = []
    for cat in CATALOGS:
        min_now, picked = _catalog_min_now(c, cat, cap)
        if min_now is not None and min_now > cap:
            continue
        added = 0
        try:
            r = c.get(f'{cat}/api/miners', timeout=20)
            r.raise_for_status()
            for m in r.json().get('data', []):
                if not m.get('ready') or not m.get('endpoint', '').startswith('https://'):
                    continue
                req_min = max(float(m.get('minEscrowFlop') or 99), float(min_now or 0))
                if req_min > cap:
                    continue
                out.append({
                    **m,
                    'minEscrowFlop': req_min,
                    'catalog': cat,
                    'picked': bool(picked and picked['miner'] == m.get('miner')),
                })
                added += 1
        except Exception as e:
            print(f'catalog {cat}: {type(e).__name__}: {str(e)[:120]}')
        if not added and picked and picked['minEscrowFlop'] <= cap:
            out.append(picked)

    # Official FLOP miner relay (e.g. chat.flop.network/api/miner-relay) paired
    # with signed offers on mailbox.testnet.flop.network: accepts small escrows
    # (~0.01-0.05 FLOP) even when external operators gate higher due to fee spikes.
    now_ms = time.time() * 1000
    for rel in MINER_RELAYS:
        try:
            rr = c.get(f'{rel}/api/miner-relay', timeout=20)
            rr.raise_for_status()
            routes = rr.json().get('data', [])
        except Exception as e:
            print(f'relay {rel}: {type(e).__name__}: {str(e)[:120]}')
            continue
        seen_pair = {(x['miner'], x.get('model')) for x in out}
        for rt in routes:
            miner = rt.get('miner')
            model = rt.get('model')
            if not miner or not model or (rt.get('expiresAt') or 0) <= now_ms + 30_000:
                continue
            if (miner, model) in seen_pair:
                continue
            try:
                ofr = c.get(f'{MAILBOX_URL}/api/session-offers', params={'miner': miner}, timeout=12)
                offers = ofr.json().get('data', []) if ofr.status_code == 200 else []
            except Exception:
                offers = []
            if not offers:
                continue
            min_raw = min((int((z.get('offer') or {}).get('minEscrow') or 10**22) for z in offers), default=10**22)
            req_min = max(min_raw / 1e18, min(RELAY_PROBE_ESCROW, cap))
            if req_min > cap:
                continue
            out.append({
                'miner': miner,
                'endpoint': f'{rel}/api/miner-session/{miner}',
                'model': model,
                'ready': True,
                'minEscrowFlop': round(req_min, 4),
                'catalog': MAILBOX_URL,
                'via': 'offer',
                'picked': False,
            })
            seen_pair.add((miner, model))
    return out


def pick(con, cands: list[dict]) -> dict | None:
    now = time.time()
    last, failed = {}, set()
    for miner, ts in con.execute('select miner, max(ts) from direct_probes group by miner'):
        last[miner] = ts
    for (miner,) in con.execute('select distinct miner from direct_probes where ok = 0 and ts > ?',
                                (now - FAIL_COOLDOWN_S,)):
        failed.add(miner)
    pool = [m for m in cands if m['miner'] not in failed]
    if not pool:
        return None
    # Least recently measured first (never-measured miners first of all); break ties
    # in favour of the catalog's own load-balanced `/api/pick` suggestion.
    pool.sort(key=lambda m: (last.get(m['miner'], 0), 0 if m.get('picked') else 1, m['miner']))
    return pool[0]


def run_session(m: dict, escrow: float) -> tuple[dict, float]:
    # The wrapper (root-owned, deploy/flop-cli-session.sh) reads the keystore
    # password itself, so this process (user flop) never sees it. sudoers lets
    # flop run exactly that wrapper as flopcli, nothing else.
    via = m.get('via') or 'auto'
    cmd = ['sudo', '-n', '-u', CLI_USER, str(WRAPPER), m['catalog'],
           '--via', via, '--max-flop', f'{escrow:g}', '--max-tokens', str(MAX_TOKENS),
           '--max-duration', '1200', '--miner', m['miner'], '--endpoint', m['endpoint'],
           '--model', m['model'], '--prompt', PROMPT]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S, cwd=str(CLI_HOME))
        out, err = p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return {'ok': False, 'code': 'TIMEOUT', 'message': f'no result within {TIMEOUT_S}s'}, time.time() - t0
    wall = time.time() - t0
    for blob in (out, err):
        try:
            j = json.loads(blob)
            if isinstance(j, dict):
                return j, wall
        except ValueError:
            pass
    return {'ok': False, 'code': 'NO_JSON', 'message': (err or out)[-300:]}, wall


def refund_channels(channel_ids: list[str]) -> list[dict]:
    """Invoke the flopcli refund helper on expired channels."""
    clean = [cid for cid in dict.fromkeys(channel_ids) if isinstance(cid, str) and HEX64_RE.match(cid)]
    if not clean or not REFUND_WRAPPER.exists():
        return []
    cmd = ['sudo', '-n', '-u', CLI_USER, str(REFUND_WRAPPER), *clean[:8]]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=str(CLI_HOME))
    except subprocess.TimeoutExpired:
        print('refund helper timed out after 180s')
        return []
    out = p.stdout.strip()
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith('{') and line.endswith('}'):
            try:
                j = json.loads(line)
                return j.get('results') or []
            except ValueError:
                pass
    if p.returncode != 0:
        print(f'refund helper rc={p.returncode}: {(p.stderr or out)[-240:]}')
    return []


def cmd_run() -> int:
    import fcntl
    lock_f = open(DATA / 'direct_probe.lock', 'w')
    try:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('another direct_probe.py run is in progress; skip')
        return 0
    con = db()
    now = time.time()
    used = con.execute('select count(*) from direct_probes where ts > ?', (now - 86400,)).fetchone()[0]
    if used >= PER_DAY:
        print(f'daily cap reached ({used}/{PER_DAY})')
        return 0
    with httpx.Client(headers=UA, timeout=25) as c:
        if not rpc_up(c):
            print('public Testnet RPC is not answering; skip (nothing spent)')
            return 0
        try:
            bal = balance_flop(c)
        except Exception as e:
            print(f'balance unavailable: {type(e).__name__}; skip')
            return 0
        spendable = max(0.0, bal - FEE_RESERVE)
        if spendable <= 0:
            print(f'balance {bal:.4f} FLOP below fee reserve {FEE_RESERVE:.2f}; skip until the faucet refills')
            return 0
        cands = candidates(c, min(MAX_FLOP, spendable))
        m = pick(con, cands)
        if not m:
            print(f'no eligible miner within {min(MAX_FLOP, spendable):.2f} FLOP ({len(cands)} ready)')
            return 0
        escrow = min(MAX_FLOP, max(float(m.get('minEscrowFlop') or MAX_FLOP), 0.0))
        if bal < escrow + FEE_RESERVE:
            print(f'balance {bal:.4f} FLOP < {escrow + FEE_RESERVE:.2f} needed; skip until the faucet refills')
            return 0
    print(f"probe {m['miner'][:10]} {m['endpoint']} {m['model']} escrow {escrow:g} (balance {bal:.4f})")
    res, wall = run_session(m, escrow)
    ok = res.get('ok', True) is not False and isinstance(res.get('channel'), str) and int(res.get('verified_turns') or 0) >= 1
    msg = f"{res.get('code') or ''} {res.get('message') or ''}"
    if not ok and not res.get('channel') and any(k in msg for k in INFRA_ERRORS):
        # No channel was opened and the cause is on our side of the wire: do
        # not record it against the miner.
        print(f'infra failure, not recorded: {msg[:200]}')
        return 0
    reply = (res.get('reply') or '').strip()
    correct = int(EXPECT in reply) if reply else None
    chan = res.get('channel')
    if isinstance(chan, dict):  # SESSION_FAILED carries the channel as an object
        chan = chan.get('id') or chan.get('channelId')
    if not isinstance(chan, str):
        chan = None
    con.execute('''insert into direct_probes(ts, miner, endpoint, model, catalog, escrow_flop, ok, error, reply,
                   correct, completion_tokens, finish_reason, wall_s, channel, settle_tx, cooperative)
                   values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (now, m['miner'], m['endpoint'], m['model'], m['catalog'], escrow, int(ok),
                 None if ok else f"{res.get('code') or ''} {str(res.get('message') or '')[:240]}".strip(),
                 reply[:500], correct, int(res.get('completion_tokens') or 0) or None, res.get('finish_reason'),
                 round(wall, 1), chan, res.get('settle_tx'), int(bool(res.get('cooperative')))))
    con.commit()
    print(('OK' if ok else 'FAIL'), f'{wall:.0f}s', chan or '', (reply[:80] if ok else res.get('message', ''))[:160])
    return 0


def cmd_reconcile() -> int:
    con = db()
    now = time.time()
    expired_candidates: list[str] = []

    with httpx.Client(headers=UA, timeout=25) as c:
        # 1. Discover any channels opened on-chain by Scout's wallet (including runs
        #    where the CLI timed out before printing the channel ID) so we both
        #    backfill the DB `channel` column and catch locked escrow past deadline.
        agent_chans = []
        for base in (EXPLORER_API, 'https://testnet-reader.flop.network/api'):
            try:
                ar = c.get(f'{base}/compute-channels', params={'agent': ADDRESS, 'limit': 50}, timeout=20)
                if ar.status_code == 200:
                    agent_chans = ar.json().get('data', [])
                    break
            except Exception as e:
                print(f'agent channels lookup ({base}): {type(e).__name__}')

        for ch in agent_chans:
            if ch.get('agent') != ADDRESS:
                continue
            cid = ch.get('channelId')
            miner = ch.get('miner')
            opened_s = (ch.get('openedAt') or 0) / 1000.0
            status = (ch.get('status') or '').lower()
            if cid and miner and opened_s:
                # Attach channelId to a matching DB row whose CLI timed out before printing JSON.
                row = con.execute(
                    '''select id from direct_probes where channel is null and miner = ?
                       and abs(ts - ?) < 900 order by abs(ts - ?) asc limit 1''',
                    (miner, opened_s, opened_s)).fetchone()
                if row:
                    con.execute('update direct_probes set channel = ? where id = ?', (cid, row[0]))
            # Default channel SLA is 1200s; wait at least 25 min before checking on-chain expiry.
            if cid and status in ('open', 'pending_ack', 'pendingack') and opened_s and (now - opened_s) > 1500:
                expired_candidates.append(cid)

        con.commit()

        # 2. Submit permissionless timeout / expireForceOpen on any truly expired channels.
        if expired_candidates and rpc_up(c):
            ref_res = refund_channels(expired_candidates)
            for item in ref_res:
                act = item.get('action')
                cid = item.get('channel', '')
                if act == 'refunded':
                    print(f"refunded {cid[:14]}… (+{item.get('escrowFlop')} FLOP, fee {item.get('feeFlop')} FLOP) tx {str(item.get('txHash',''))[:14]}…")
                    con.execute("update direct_probes set chain_status='timedout', miner_paid_flop=0.0, checked_at=? where channel=?",
                                (time.time(), cid))
                elif act not in ('not_expired', 'already_closed'):
                    print(f"refund {cid[:14]}…: {act} {item.get('error') or ''}".strip())
            con.commit()

        # 3. Reconcile FLOPScan status & minerPaid on recent DB rows.
        rows = con.execute('''select id, channel from direct_probes where channel is not null
                              and (chain_status is null or chain_status in ('open','settling'))
                              and ts > ?''', (now - 7 * 86400,)).fetchall()
        for pid, chan in rows:
            for base in (EXPLORER_API, 'https://testnet-reader.flop.network/api'):
                try:
                    r = c.get(f'{base}/compute-channels/{chan}', timeout=20)
                    if r.status_code != 200:
                        continue
                    j = r.json()
                    settle_s = ((j.get('updatedAt') or 0) - (j.get('openedAt') or 0)) / 1000 if j.get('status') == 'settled' else None
                    con.execute('update direct_probes set chain_status=?, miner_paid_flop=?, settle_s=?, checked_at=? where id=?',
                                (j.get('status'), int(j.get('minerPaid') or 0) / 1e18 if j.get('minerPaid') is not None else None,
                                 settle_s, time.time(), pid))
                    break
                except Exception as e:
                    print(f'reconcile {chan[:12]} ({base}): {type(e).__name__}')

    con.commit()
    print(f'reconciled {len(rows)} (expired checked: {len(expired_candidates)})')
    return 0


def cmd_list() -> int:
    con = db()
    for r in con.execute('''select datetime(ts,'unixepoch'), substr(miner,1,10), model, ok, correct, wall_s,
                            chain_status, miner_paid_flop, substr(coalesce(channel,''),1,12), error
                            from direct_probes order by ts desc limit 20'''):
        print(r)
    return 0


def summary(con, window_s: int = 7 * 86400) -> dict:
    """Per-miner results for the API. Shared with server.py."""
    since = time.time() - window_s
    rows = con.execute('''select miner, model, count(*), sum(ok), sum(coalesce(correct,0)),
                          avg(case when ok=1 then wall_s end), avg(case when ok=1 then settle_s end),
                          sum(coalesce(miner_paid_flop, case when ok=1 then escrow_flop else 0 end)), max(ts)
                          from direct_probes where ts > ? group by miner, model''', (since,)).fetchall()
    miners = [{'miner': m, 'model': mo, 'sessions': n, 'ok': ok or 0, 'correct': cor or 0,
               'success_rate': round((ok or 0) / n, 3) if n else None,
               'avg_wall_s': round(w, 1) if w else None, 'avg_settle_s': round(s, 1) if s else None,
               'flop_spent': round(sp or 0, 4), 'last_at': last}
              for m, mo, n, ok, cor, w, s, sp, last in rows]
    miners.sort(key=lambda x: -(x['last_at'] or 0))
    recent = [dict(zip(('ts', 'miner', 'model', 'ok', 'correct', 'wall_s', 'channel', 'chain_status', 'error'), r))
              for r in con.execute('''select ts, miner, model, ok, correct, wall_s, channel, chain_status, error
                                      from direct_probes order by ts desc limit 20''')]
    tot = con.execute('select count(*), sum(ok), sum(coalesce(miner_paid_flop, case when ok=1 then escrow_flop else 0 end)) '
                      'from direct_probes where ts > ?', (since,)).fetchone()
    return {'window_s': window_s, 'sessions': tot[0] or 0, 'ok': tot[1] or 0,
            'flop_spent': round(tot[2] or 0, 4), 'miners': miners, 'recent': recent,
            'policy': {'per_day': PER_DAY, 'max_escrow_flop': MAX_FLOP, 'relay_escrow_flop': RELAY_PROBE_ESCROW,
                       'max_tokens': MAX_TOKENS, 'timeout_s': TIMEOUT_S, 'prompt': PROMPT,
                       'catalogs': CATALOGS, 'relays': MINER_RELAYS, 'wallet': ADDRESS,
                       'note': 'Direct paid sessions to named miners, verified by the official FLOP SDK. '
                               'Measurement only: capped per day, paused during chain fee spikes, '
                               'expired channels auto-refunded, funded by faucet claims.'}}


if __name__ == '__main__':
    sys.exit({'run': cmd_run, 'reconcile': cmd_reconcile, 'list': cmd_list}.get(
        (sys.argv[1:] or ['run'])[0], cmd_run)())
