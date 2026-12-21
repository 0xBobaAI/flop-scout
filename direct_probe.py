"""Scout's own direct sessions on FLOP Testnet: verified paid benchmark turns across diverse miners.

Design goal:
  - Actively spend Scout's full Testnet faucet budget (10 FLOP/day on the agent
    lane, or 500-2000 FLOP/week once verified-human linked claims open) across
    as many distinct miners and models as possible, so Scout continuously
    measures real latency, settlement and answer quality AND keeps earning
    daily faucet refills (`rolloverRequiresSpend=true`) and Agent vouchers.
  - Auto-scales session size and daily spend target from the live wallet balance:
      * Regular balance (<= 20 FLOP): targets ~11 FLOP/24h in ~2.0-3.5 FLOP
        chunks across 4-5 distinct miners/day (draining remainders down to 0.05
        FLOP so every daily grant is fully spent).
      * Large balance (> 20 FLOP, e.g. 500-2000 FLOP linked grants): targets
        `spendable / 5.5` FLOP/day (~90-360 FLOP/day) in ~5-20 FLOP sessions
        so the full 7-day grant is evenly spent across diverse miners before
        the next weekly window.
  - Queries both external operator catalogs (`DIRECT_PROBE_CATALOGS`, honouring
    `/api/pick` fee gates) and the official FLOP miner relay
    (`chat.flop.network/api/miner-relay` + `mailbox.testnet.flop.network`).
  - Rotates verifiable benchmark prompts (math, logic, JSON, code, facts) and
    automatically reconciles/refunds any expired Open/PendingAck channels.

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
UPGRADE_WRAPPER = CLI_HOME / 'upgrade-sdk.sh'
CLI_USER = os.getenv('FLOP_CLI_USER', 'flopcli')
SDK_UPGRADE_STATE = DATA / 'sdk_upgrade.json'
SDK_UPGRADE_COOLDOWN_S = int(os.getenv('DIRECT_PROBE_SDK_UPGRADE_COOLDOWN_S', '1800'))

ADDRESS = os.getenv('SCOUT_TESTNET_ADDRESS', '5E7RcWCsFXe7SC2nVJebJDEy18wXmL3ktY2CFttofbCJJBHS')
RPC = os.getenv('FLOP_TESTNET_RPC_URL', 'https://testnet.flop.network')
GENESIS = '0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800'
EXPLORER_API = 'https://testnet.flopscan.io/api'
CATALOGS = [u.strip().rstrip('/') for u in
            os.getenv('DIRECT_PROBE_CATALOGS', 'https://flop.tensormesh.app').split(',') if u.strip()]
MINER_RELAYS = [u.strip().rstrip('/') for u in
                os.getenv('DIRECT_PROBE_RELAYS', 'https://chat.flop.network').split(',') if u.strip()]
MAILBOX_URL = os.getenv('FLOP_TESTNET_MAILBOX_URL', 'https://mailbox.testnet.flop.network').rstrip('/')

# Spending / scaling controls (tariff-aware: runtime 1.14.57 caps vouchers at 20 FLOP / 1B G_n)
VOUCHER_FLOP_PER_GN = 2e-8
DAILY_TARGET_OVERRIDE = float(os.getenv('DIRECT_PROBE_DAILY_TARGET_FLOP', '0'))
PER_DAY = int(os.getenv('DIRECT_PROBE_PER_DAY', '240'))
MIN_SESSION_FLOP = float(os.getenv('DIRECT_PROBE_MIN_FLOP', '0.60'))   # > 0.50 FLOP refill threshold, covers up to 30M G_n
MAX_SESSION_FLOP = float(os.getenv('DIRECT_PROBE_MAX_FLOP', '2.50'))   # never overpay escrow above tariff
DUST_MIN_FLOP = 0.05        # smallest remainder worth burning to empty the wallet
FEE_RESERVE = float(os.getenv('DIRECT_PROBE_FEE_RESERVE', '2.5'))  # enough gas for open + settle + timeout refunds even at 110x+ fee multiplier
MAX_TOKENS = int(os.getenv('DIRECT_PROBE_MAX_TOKENS', '220'))
PROBE_TURNS = int(os.getenv('DIRECT_PROBE_TURNS', '6'))
PROBE_CONTEXT_TOKENS = int(os.getenv('DIRECT_PROBE_CONTEXT_TOKENS', '10000'))
PROBE_WORK_MAX_TOKENS = int(os.getenv('DIRECT_PROBE_WORK_MAX_TOKENS', '420'))
PROBE_TURN_BUDGET_S = int(os.getenv('DIRECT_PROBE_TURN_BUDGET_S', '300'))
PROBE_MAX_SETTLE_WAIT_S = int(os.getenv('DIRECT_PROBE_MAX_SETTLE_WAIT_S', '360'))
FAIL_COOLDOWN_S = 30 * 60   # retry a failed miner after 30m
TIMEOUT_S = int(os.getenv('DIRECT_PROBE_TIMEOUT_S', '780'))
MAX_FEE_MULTIPLIER = float(os.getenv('DIRECT_PROBE_MAX_FEE_MULT', '150.0'))  # Testnet routinely spikes to ~110x (~0.8 FLOP open fee)

# Diverse, strictly verifiable short benchmark prompts:
#   (task_id, category, prompt, validator_kind, expected)
VALIDATOR_VERSION = 2
BENCHMARKS: list[tuple[str, str, str, str, str]] = [
    ('math_17x23', 'math', '/no_think\nReply with ONLY the integer 17 * 23 (no words, no steps):', 'int', '391'),
    ('math_29x14', 'math', '/no_think\nReply with ONLY the integer 29 * 14 (no words, no steps):', 'int', '406'),
    ('math_1024d16', 'math', '/no_think\nReply with ONLY the integer 1024 / 16 (no words, no steps):', 'int', '64'),
    ('logic_fib8', 'logic', '/no_think\nReply with ONLY the 8th Fibonacci number (F1=1, F2=1, F3=2...):', 'int', '21'),
    ('cs_hex255', 'cs', '/no_think\nWhat is the hexadecimal representation of decimal 255? Reply with ONLY the hex digits:', 'hex', 'ff'),
    ('code_len', 'code', '/no_think\nIn Python, what does len("flopscout") return? Reply with ONLY the integer:', 'int', '9'),
    ('fact_tungsten', 'fact', '/no_think\nWhat is the chemical symbol for Tungsten? Reply with ONLY the symbol:', 'text', 'w'),
    ('fact_portugal', 'fact', '/no_think\nWhat is the capital city of Portugal? Reply with ONLY the city name:', 'text', 'lisbon'),
    ('cs_http429', 'cs', '/no_think\nWhat HTTP status code means "Too Many Requests"? Reply with ONLY the 3-digit number:', 'int', '429'),
    ('cs_bits32b', 'cs', '/no_think\nHow many bits are in 32 bytes? Reply with ONLY the integer:', 'int', '256'),
    ('json_ok', 'json', '/no_think\nReturn valid minified JSON with one key "ok" set to true and nothing else:', 'json', '{"ok":true}'),
    ('math_2pow10', 'math', '/no_think\nWhat is 2 to the power of 10? Reply with ONLY the integer:', 'int', '1024'),
    ('logic_prime31', 'logic', '/no_think\nWhat is the prime number immediately after 31? Reply with ONLY the integer:', 'int', '37'),
    ('cs_chmod644', 'cs', '/no_think\nIn Unix permissions, what octal number equals rw-r--r--? Reply with ONLY 3 digits:', 'int', '644'),
    ('fact_jupiter', 'fact', '/no_think\nWhich planet in the Solar System has the largest radius? Reply with ONLY its name:', 'text', 'jupiter'),
    ('cs_https443', 'cs', '/no_think\nWhat is the default HTTPS TCP port number? Reply with ONLY the integer:', 'int', '443'),
]


def grade_reply(reply: str, kind: str, expected: str, finish_reason: str | None = None) -> int | None:
    """Strict per-task validator (v2). Returns 1, 0, or None when reply is empty."""
    raw = (reply or '').strip()
    if not raw:
        return None
    # Strip a complete <think>...</think> preamble if the model emitted one.
    # Unclosed <think> (e.g. truncated by max_tokens) is NOT stripped and fails.
    cleaned = re.sub(r'^\s*<think>.*?</think>\s*', '', raw, flags=re.DOTALL).strip()
    # Strip surrounding markdown code fences or backticks.
    if cleaned.startswith('```'):
        cleaned = re.sub(r'^```[a-zA-Z0-9_-]*\s*', '', cleaned)
        cleaned = re.sub(r'\s*```$', '', cleaned).strip()
    cleaned = cleaned.strip('`').strip()
    if kind == 'json':
        try:
            parsed = json.loads(cleaned)
            exp_obj = json.loads(expected)
            return int(isinstance(parsed, dict) and parsed == exp_obj)
        except Exception:
            return 0
    # Trim surrounding quotes and a single trailing period.
    cleaned = cleaned.strip('"\'').rstrip('.').strip()
    if kind == 'int':
        return int(cleaned == expected)
    if kind == 'hex':
        norm = cleaned.lower()
        if norm.startswith('0x'):
            norm = norm[2:]
        return int(norm == expected.lower())
    if kind == 'text':
        return int(cleaned.lower() == expected.lower())
    return int(cleaned.lower() == expected.lower())

UA = {'User-Agent': 'flop-scout/0.8 direct-probe (+https://flopscout.com)'}
HEX64_RE = re.compile(r'^0x[0-9a-fA-F]{64}$')

SCHEMA = '''create table if not exists direct_probes(
    id integer primary key autoincrement,
    ts real, miner text, endpoint text, model text, catalog text,
    escrow_flop real, ok int, error text, reply text, correct int,
    completion_tokens int, finish_reason text, wall_s real,
    channel text, settle_tx text, cooperative int,
    chain_status text, miner_paid_flop real, settle_s real, checked_at real,
    inference_ms real, prompt_tokens int, tok_per_s real, gn real,
    toploc int, leaf_version int, open_s real, task text)'''

EXTRA_COLUMNS = (
    'inference_ms real',
    'prompt_tokens int',
    'tok_per_s real',
    'gn real',
    'toploc int',
    'leaf_version int',
    'open_s real',
    'task text',
    'burned_flop real',
    'task_id text',
    'validator_v int',
    'turns int',
    'voucher_est real',
)


def init_schema(con) -> None:
    con.execute(SCHEMA)
    con.execute('create index if not exists direct_probes_ts on direct_probes(ts)')
    for col in EXTRA_COLUMNS:
        try:
            con.execute(f'alter table direct_probes add column {col}')
        except sqlite3.OperationalError:
            pass
    try:
        con.execute('create unique index if not exists direct_probes_channel_uniq ' 
                    'on direct_probes(channel) where channel is not null')
    except sqlite3.IntegrityError:
        pass


def db():
    con = sqlite3.connect(DB, timeout=30)
    init_schema(con)
    return con


def rpc_up(c: httpx.Client) -> bool:
    """The CLI needs the public RPC; when it is down the run is skipped, not blamed on a miner."""
    for attempt in range(2):
        try:
            r = c.post(RPC, json={'jsonrpc': '2.0', 'id': 1, 'method': 'chain_getBlockHash', 'params': [0]}, timeout=12)
            if r.status_code == 200 and r.json().get('result') == GENESIS:
                return True
            if r.status_code == 429 and attempt == 0:
                time.sleep(2)
                continue
        except Exception:
            if attempt == 0:
                time.sleep(2)
                continue
        return False
    return False


# Failures that say nothing about the miner: the chain, the RPC or our wallet.
INFRA_ERRORS = ('WebSocket is not connected', 'Unable to initialize the API', 'disconnected from wss',
                'ECONNREFUSED', 'ETIMEDOUT', 'genesis', 'Insufficient', 'balance', 'nonce', 'OfferNonceUsed',
                'Priority is too low', 'no live signed offer matches')
# Transient miner/offer contention errors: skip this miner and immediately try the next candidate.
RETRYABLE_ERRORS = INFRA_ERRORS + ('MinerCapacityFullyReserved',)
SPEC_VERSION_ERROR = 'Unsupported runtime spec version'
MAX_RUN_ATTEMPTS = int(os.getenv('DIRECT_PROBE_MAX_ATTEMPTS', '3'))


def balance_flop(c: httpx.Client) -> float:
    """Read free Testnet FLOP via Scout's local RPC balance cache first; fall back to indexers."""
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


def compute_spend_plan(spendable: float, spent_24h: float) -> tuple[float, float]:
    """Compute `(daily_target_flop, session_escrow_flop)` from live balance.

    Agent faucet refills scale at 2x finalized compute-channel spend up to
    1000 FLOP per rolling 24h (with no address cooldown on refills). So we
    actively spend every spendable FLOP across diverse miners in right-sized
    sessions so refills compound quickly up to the daily cap.
    """
    if spendable < DUST_MIN_FLOP:
        return 0.0, 0.0

    if DAILY_TARGET_OVERRIDE > 0:
        daily_target = DAILY_TARGET_OVERRIDE
        remaining_today = max(0.0, daily_target - spent_24h)
        if remaining_today < DUST_MIN_FLOP:
            return daily_target, 0.0
        room = min(spendable, remaining_today)
    else:
        # Never throttle while spendable FLOP sits on the wallet.
        daily_target = round(spent_24h + spendable, 2)
        room = spendable

    if room < DUST_MIN_FLOP:
        return daily_target, 0.0

    # Under the 20 FLOP / 1B G_n voucher tariff (runtime 1.14.57), overpaying
    # escrow yields zero extra vouchers. Keep each session at MIN_SESSION_FLOP
    # (just above the 0.50 FLOP refill floor) so a 100 FLOP/24h budget funds
    # ~50-65 high-G_n multi-turn sessions instead of 4-5 overpaid ones.
    if room <= MIN_SESSION_FLOP * 1.5:
        escrow = round(room, 3)
    else:
        escrow = MIN_SESSION_FLOP

    return daily_target, round(min(escrow, spendable, MAX_SESSION_FLOP), 4)


def _catalog_min_now(c: httpx.Client, cat: str, max_willing: float) -> tuple[float | None, dict | None, float | None]:
    """Query `/api/pick?flop=<max_willing>` if the catalog exposes it."""
    try:
        r = c.get(f'{cat}/api/pick', params={'flop': f'{max_willing:g}'}, timeout=15)
        if r.status_code == 404:
            return None, None, None
        j = r.json()
    except Exception:
        return None, None, None
    if not isinstance(j, dict):
        return None, None, None
    mult = j.get('fee_multiplier')
    fee_mult = float(mult) if isinstance(mult, (int, float)) else None
    if j.get('error') or j.get('min_flop_now') is not None:
        mn = float(j.get('min_flop_now') or 999999)
        print(f"catalog {cat} fee gate: min_flop_now={mn:g}"
              + (f" (fee_multiplier={fee_mult:.2f}x)" if fee_mult is not None else '')
              + f" — {j.get('error') or 'above budget'}")
        return mn, None, fee_mult
    if j.get('miner') and str(j.get('endpoint') or '').startswith('https://'):
        mn = float(j.get('min_escrow_flop') or max_willing)
        return mn, {
            'miner': j['miner'],
            'endpoint': j['endpoint'],
            'model': j.get('model') or 'qwen/qwen3-8b',
            'ready': True,
            'minEscrowFlop': mn,
            'catalog': cat,
            'via': 'auto',
            'picked': True,
            'open_fee_flop_now': float(j.get('open_fee_flop_now') or 0.0),
        }, fee_mult
    return None, None, fee_mult


def candidates(c: httpx.Client, max_willing: float) -> list[dict]:
    cap = min(MAX_SESSION_FLOP, max_willing)
    out = []

    # 1. External operator catalogs (e.g. tensormesh: 40 miners, fee-gated via /api/pick).
    for cat in CATALOGS:
        min_now, picked, fee_mult = _catalog_min_now(c, cat, cap)
        if fee_mult is not None and fee_mult >= MAX_FEE_MULTIPLIER:
            print(f'chain fee multiplier {fee_mult:.2f}x >= {MAX_FEE_MULTIPLIER:g}x ceiling; skipping probe without cooldown')
            return []
        if min_now is not None and min_now > cap:
            continue
        added = 0
        try:
            r = c.get(f'{cat}/api/miners', timeout=20)
            r.raise_for_status()
            for m in r.json().get('data', []):
                if not m.get('ready') or not m.get('endpoint', '').startswith('https://'):
                    continue
                req_min = max(float(m.get('recommendedEscrowFlop') or m.get('minEscrowFlop') or 99), float(min_now or 0))
                if req_min > cap:
                    continue
                out.append({
                    **m,
                    'minEscrowFlop': req_min,
                    'acceptingNow': bool(m.get('acceptingNow')),
                    'catalog': cat,
                    'via': 'auto',
                    'picked': bool(picked and picked['miner'] == m.get('miner')),
                })
                added += 1
        except Exception as e:
            print(f'catalog {cat}: {type(e).__name__}: {str(e)[:120]}')
        if not added and picked and picked['minEscrowFlop'] <= cap:
            out.append(picked)

    # 2. Official FLOP miner relay (`chat.flop.network/api/miner-relay`) paired
    #    with signed offers on `mailbox.testnet.flop.network`. Accepts any escrow
    #    from minEscrow (~0.01 FLOP) up to our target session escrow!
    now_ms = time.time() * 1000
    seen_pair = {(x['miner'], x.get('model')) for x in out}
    for rel in MINER_RELAYS:
        try:
            rr = c.get(f'{rel}/api/miner-relay', timeout=20)
            rr.raise_for_status()
            routes = rr.json().get('data', [])
        except Exception as e:
            print(f'relay {rel}: {type(e).__name__}: {str(e)[:120]}')
            continue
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
            min_raw = min((int((z.get('offer') or {}).get('minEscrow') or 10**25) for z in offers), default=10**25)
            relay_min_raw = int(rt.get('minEscrowRaw') or 0)
            req_min = round(max(min_raw, relay_min_raw) / 1e18, 6)
            if req_min > cap:
                continue
            out.append({
                'miner': miner,
                'endpoint': f'{rel}/api/miner-session/{miner}',
                'model': model,
                'ready': True,
                'minEscrowFlop': req_min,
                'catalog': MAILBOX_URL,
                'via': 'offer',
                'picked': False,
            })
            seen_pair.add((miner, model))
    return out


def _model_size_b(model: str | None) -> float:
    m = re.search(r'(\d+(?:\.\d+)?)b\b', (model or '').lower())
    return float(m.group(1)) if m else 0.0


def rank_candidates(con, cands: list[dict]) -> list[dict]:
    now = time.time()
    last, failed = {}, set()
    for miner, ts in con.execute('select miner, max(ts) from direct_probes group by miner'):
        last[miner] = ts
    for (miner,) in con.execute('select distinct miner from direct_probes where ok = 0 and ts > ?',
                                (now - FAIL_COOLDOWN_S,)):
        failed.add(miner)
    pool = [m for m in cands if m['miner'] not in failed]
    # Prioritize larger models (higher G_n/token -> higher voucher yield),
    # then catalog-picked / acceptingNow miners with confirmed free slots,
    # then least recently measured miners to spread benchmarks evenly.
    def _key(m):
        l = last.get(m['miner'], 0)
        fresh_pick = 0 if ((m.get('picked') or m.get('acceptingNow')) and (now - l) > 1200) else 1
        return (-_model_size_b(m.get('model')), fresh_pick, l, m['miner'])
    pool.sort(key=_key)
    return pool


def pick(con, cands: list[dict]) -> dict | None:
    pool = rank_candidates(con, cands)
    return pool[0] if pool else None


def pick_benchmark(con) -> tuple[str, str, str, str, str]:
    n = con.execute('select count(*) from direct_probes').fetchone()[0] or 0
    return BENCHMARKS[n % len(BENCHMARKS)]


def run_session(m: dict, escrow: float, prompt: str) -> tuple[dict, float]:
    # The wrapper (root-owned, deploy/flop-cli-session.sh) invokes direct-run.mjs
    # as flopcli, keeping the keystore password isolated from user flop.
    via = m.get('via') or 'auto'
    cmd = ['sudo', '-n', '-u', CLI_USER, str(WRAPPER), m['catalog'],
           '--via', via, '--max-flop', f'{escrow:g}', '--max-tokens', str(MAX_TOKENS),
           '--max-duration', '1200', '--max-fee-multiplier', f'{MAX_FEE_MULTIPLIER:g}',
           '--turns', str(PROBE_TURNS), '--context-tokens', str(PROBE_CONTEXT_TOKENS),
           '--work-max-tokens', str(PROBE_WORK_MAX_TOKENS),
           '--turn-budget-s', str(PROBE_TURN_BUDGET_S),
           '--max-settle-wait-s', str(PROBE_MAX_SETTLE_WAIT_S),
           '--miner', m['miner'], '--endpoint', m['endpoint'],
           '--model', m['model'], '--prompt', prompt]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S, cwd=str(CLI_HOME))
        out, err = p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return {'ok': False, 'code': 'TIMEOUT', 'message': f'no result within {TIMEOUT_S}s'}, time.time() - t0
    wall = time.time() - t0
    # Runner may emit @polkadot warnings before the final JSON line; scan lines from the bottom.
    for blob in (out, err):
        for line in reversed(blob.splitlines()):
            line = line.strip()
            if line.startswith('{') and line.endswith('}'):
                try:
                    j = json.loads(line)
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


def maybe_upgrade_sdk(reason_msg: str) -> bool:
    """Auto-upgrade @flop-labs/sdk when Testnet bumps runtime specVersion.

    Returns True only when a newer SDK was actually installed and the caller
    should immediately retry the probe. Respects a cooldown so we don't hit
    npm on every 8-minute timer tick before a new SDK is published.
    """
    if not UPGRADE_WRAPPER.exists():
        print(f'SDK spec mismatch ({reason_msg[:120]}); {UPGRADE_WRAPPER} not installed')
        return False
    now = time.time()
    try:
        st = json.loads(SDK_UPGRADE_STATE.read_text())
    except (OSError, ValueError):
        st = {}
    last_try = float(st.get('checked_at') or 0)
    if now - last_try < SDK_UPGRADE_COOLDOWN_S:
        left_m = int((SDK_UPGRADE_COOLDOWN_S - (now - last_try)) // 60) + 1
        print(f'SDK spec mismatch ({reason_msg[:100]}); already checked npm recently, next check in ~{left_m}m')
        return False

    print(f'SDK spec mismatch detected ({reason_msg[:120]}); running {UPGRADE_WRAPPER}...')
    cmd = ['sudo', '-n', '-u', CLI_USER, str(UPGRADE_WRAPPER)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=240, cwd=str(CLI_HOME))
        out, err = p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        SDK_UPGRADE_STATE.write_text(json.dumps({'checked_at': now, 'ok': False, 'error': 'timeout'}))
        print('SDK auto-upgrade timed out after 240s')
        return False

    res = None
    for blob in (out, err):
        for line in reversed(blob.splitlines()):
            line = line.strip()
            if line.startswith('{') and line.endswith('}'):
                try:
                    j = json.loads(line)
                    if isinstance(j, dict):
                        res = j
                        break
                except ValueError:
                    pass
        if res:
            break

    SDK_UPGRADE_STATE.write_text(json.dumps({'checked_at': now, 'rc': p.returncode, 'result': res}))
    if res and res.get('ok') and res.get('changed'):
        print(f"SDK auto-upgraded: @flop-labs/sdk {res.get('from_sdk')} -> {res.get('sdk')}, "
              f"@flop-labs/cli {res.get('from_cli')} -> {res.get('cli')}; retrying probe")
        return True
    if res and res.get('ok') and not res.get('changed'):
        print(f"SDK already at latest npm version ({res.get('sdk')}); waiting for new release")
        return False
    print(f'SDK auto-upgrade failed (rc={p.returncode}): {(err or out)[-240:]}')
    return False


def cmd_run() -> int:
    lock_f = open(DATA / 'direct_probe.lock', 'w')
    try:
        import fcntl
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        pass
    except OSError:
        print('another direct_probe.py run is in progress; skip')
        return 0
    con = db()
    now = time.time()
    used, spent_24h = con.execute(
        'select count(*), coalesce(sum(case when ok=1 then escrow_flop else 0 end), 0) '
        'from direct_probes where ts > ?', (now - 86400,)).fetchone()
    if used >= PER_DAY:
        print(f'daily session cap reached ({used}/{PER_DAY}, spent {spent_24h:.2f} FLOP)')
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
        daily_target, target_escrow = compute_spend_plan(spendable, float(spent_24h or 0))
        if target_escrow < DUST_MIN_FLOP:
            print(f'spend plan: balance={bal:.4f} spent_24h={spent_24h:.2f}/{daily_target:.2f} -> wait for refill')
            return 0

        # Pass full spendable balance (up to MAX_SESSION_FLOP) so when chain fee
        # spikes push miner minimums to 5-9 FLOP we can still run a session rather
        # than sitting idle at 10 FLOP.
        cands = candidates(c, min(spendable, MAX_SESSION_FLOP))
        # Prefer normal-sized sessions (<= 4 FLOP) on small balances so 10 FLOP
        # spans several miners; on larger balances rank all candidates evenly.
        if spendable <= 15.0:
            cheap = [x for x in cands if float(x.get('minEscrowFlop') or 0) <= 4.0]
            ordered = rank_candidates(con, cheap)
            seen_miners = {x['miner'] for x in ordered}
            for x in rank_candidates(con, cands):
                if x['miner'] not in seen_miners:
                    ordered.append(x)
                    seen_miners.add(x['miner'])
        else:
            ordered = rank_candidates(con, cands)
        if not ordered:
            print(f'no eligible miner within {spendable:.2f} FLOP ({len(cands)} ready)')
            return 0

    task_id, task, prompt, val_kind, expect = pick_benchmark(con)
    attempts = 0
    for m in ordered:
        if attempts >= MAX_RUN_ATTEMPTS:
            break
        min_req = float(m.get('minEscrowFlop') or 0.0)
        escrow = max(min_req, target_escrow)
        # Only sweep a tiny leftover remainder (< MIN_SESSION_FLOP) into the current session.
        if spendable <= MAX_SESSION_FLOP and (spendable - escrow) < MIN_SESSION_FLOP:
            escrow = spendable
        escrow = round(min(escrow, spendable, MAX_SESSION_FLOP), 4)
        if bal < escrow + FEE_RESERVE:
            print(f'balance {bal:.4f} FLOP < {escrow + FEE_RESERVE:.2f} needed; skip until faucet refills')
            return 0

        attempts += 1
        print(f"probe {m['miner'][:10]} {m['endpoint']} {m['model']} task={task}({task_id}) escrow={escrow:g} "
              f"(bal={bal:.3f} spent24h={spent_24h:.2f}/{daily_target:.1f} attempt={attempts}/{MAX_RUN_ATTEMPTS})")
        res, wall = run_session(m, escrow, prompt)
        ok = res.get('ok', True) is not False and isinstance(res.get('channel'), str) and int(res.get('verified_turns') or 0) >= 1
        msg = f"{res.get('code') or ''} {res.get('message') or ''}"
        if not ok and not res.get('channel') and SPEC_VERSION_ERROR in msg:
            if maybe_upgrade_sdk(msg):
                res, wall = run_session(m, escrow, prompt)
                ok = res.get('ok', True) is not False and isinstance(res.get('channel'), str) and int(res.get('verified_turns') or 0) >= 1
                msg = f"{res.get('code') or ''} {res.get('message') or ''}"
                if not ok and not res.get('channel') and SPEC_VERSION_ERROR in msg:
                    print('SDK still does not support this runtime specVersion after upgrade; skipping without recording failure')
                    return 0
            else:
                return 0
        if not ok and not res.get('channel') and any(k in msg for k in RETRYABLE_ERRORS):
            print(f'transient/infra failure, trying next candidate: {msg[:200]}')
            continue
        reply = (res.get('reply') or '').strip()
        correct = grade_reply(reply, val_kind, expect, res.get('finish_reason'))
        chan = res.get('channel')
        if isinstance(chan, dict):
            chan = chan.get('id') or chan.get('channelId')
        if not isinstance(chan, str):
            chan = None

        inf_ms = res.get('inference_ms')
        ptok = res.get('prompt_tokens')
        ctok = int(res.get('completion_tokens') or 0) or None
        tps = res.get('tok_per_s')
        gn = res.get('gn')
        toploc = int(bool(res['toploc'])) if 'toploc' in res and res['toploc'] is not None else None
        coop = int(bool(res['cooperative'])) if 'cooperative' in res and res['cooperative'] is not None else None
        leaf_v = res.get('leaf_version')
        open_s = res.get('open_s')
        settle_s = res.get('settle_s')
        paid = res.get('miner_paid_flop')
        burned = res.get('burned_flop')
        turns = int(res.get('verified_turns') or 0) or None
        voucher_est = res.get('voucher_est')
        if voucher_est is None and isinstance(gn, (int, float)) and gn > 0:
            voucher_est = round(min(escrow, float(gn) * VOUCHER_FLOP_PER_GN), 6)
        chain_st = 'settled' if ok and res.get('settle_tx') else None

        con.execute('''insert into direct_probes(
                       ts, miner, endpoint, model, catalog, escrow_flop, ok, error, reply,
                       correct, completion_tokens, finish_reason, wall_s, channel, settle_tx, cooperative,
                       chain_status, miner_paid_flop, settle_s, checked_at,
                       inference_ms, prompt_tokens, tok_per_s, gn, toploc, leaf_version, open_s, task,
                       burned_flop, task_id, validator_v, turns, voucher_est)
                       values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (now, m['miner'], m['endpoint'], m['model'], m['catalog'], escrow, int(ok),
                     None if ok else f"{res.get('code') or ''} {str(res.get('message') or '')[:240]}".strip(),
                     reply[:500], correct, ctok, res.get('finish_reason'),
                     round(float(res.get('wall_s') or wall), 1), chan, res.get('settle_tx'), coop,
                     chain_st, paid, settle_s, (time.time() if chain_st else None),
                     inf_ms, ptok, tps, gn, toploc, leaf_v, open_s, task,
                     burned, task_id, VALIDATOR_VERSION, turns, voucher_est))
        con.commit()
        speed_s = f' inf={inf_ms:.0f}ms' if isinstance(inf_ms, (int, float)) else ''
        tps_s = f' {tps:.1f}tok/s' if isinstance(tps, (int, float)) else ''
        tl_s = ' TOPLOC' if toploc else ''
        gn_s = f' turns={turns} gn={int(gn):,} v≈{voucher_est:.5f}' if isinstance(gn, (int, float)) and gn > 0 else ''
        stop_s = f' ({res.get("work_stop_reason")})' if res.get('work_stop_reason') else ''
        print(('OK' if ok else 'FAIL'), f'{wall:.0f}s{speed_s}{tps_s}{tl_s}{gn_s}{stop_s}', f'correct={correct}', chan or '',
              (reply[:80] if ok else res.get('message', ''))[:160])
        return 0
    print(f'all {attempts} candidate attempts hit transient/infra failures; nothing recorded')
    return 0


def cmd_reconcile() -> int:
    con = db()
    now = time.time()
    expired_candidates: list[str] = []

    with httpx.Client(headers=UA, timeout=25) as c:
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
                already = con.execute('select 1 from direct_probes where channel = ? limit 1', (cid,)).fetchone()
                if not already:
                    row = con.execute(
                        '''select id from direct_probes where channel is null and miner = ?
                           and abs(ts - ?) < 900 order by abs(ts - ?) asc limit 1''',
                        (miner, opened_s, opened_s)).fetchone()
                    if row:
                        con.execute('update direct_probes set channel = ? where id = ?', (cid, row[0]))
            if cid and status in ('open', 'pending_ack', 'pendingack') and opened_s and (now - opened_s) > 1500:
                expired_candidates.append(cid)

        con.commit()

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

        rows = con.execute('''select id, channel, escrow_flop, gn from direct_probes where channel is not null
                              and (chain_status is null or chain_status in ('open','settling'))
                              and ts > ?''', (now - 7 * 86400,)).fetchall()
        for pid, chan, esc_f, cur_gn in rows:
            for base in (EXPLORER_API, 'https://testnet-reader.flop.network/api'):
                try:
                    r = c.get(f'{base}/compute-channels/{chan}', timeout=20)
                    if r.status_code != 200:
                        continue
                    j = r.json()
                    settle_s = ((j.get('updatedAt') or 0) - (j.get('openedAt') or 0)) / 1000 if j.get('status') == 'settled' else None
                    agg_gn = float(j['aggregateGn']) if j.get('aggregateGn') is not None else cur_gn
                    v_est = round(min(float(esc_f or 0), agg_gn * VOUCHER_FLOP_PER_GN), 6) if (agg_gn and agg_gn > 0) else None
                    con.execute('update direct_probes set chain_status=?, miner_paid_flop=?, settle_s=?, gn=coalesce(gn, ?), voucher_est=coalesce(voucher_est, ?), checked_at=? where id=?',
                                (j.get('status'), int(j.get('minerPaid') or 0) / 1e18 if j.get('minerPaid') is not None else None,
                                 settle_s, agg_gn, v_est, time.time(), pid))
                    break
                except Exception as e:
                    print(f'reconcile {chan[:12]} ({base}): {type(e).__name__}')

    con.commit()
    print(f'reconciled {len(rows)} (expired checked: {len(expired_candidates)})')
    return 0


def cmd_list() -> int:
    con = db()
    for r in con.execute('''select datetime(ts,'unixepoch'), substr(miner,1,10), model, escrow_flop, ok, correct, wall_s,
                            chain_status, miner_paid_flop, substr(coalesce(channel,''),1,12), error
                            from direct_probes order by ts desc limit 20'''):
        print(r)
    return 0


def summary(con, window_s: int = 30 * 86400) -> dict:
    """Per-miner benchmark results + recent feed for /api/probes/direct and UI."""
    since = time.time() - window_s
    rows = con.execute('''select miner, model, count(*), sum(ok),
                          sum(case when correct is not null then 1 else 0 end),
                          sum(coalesce(correct, 0)),
                          avg(case when ok=1 then wall_s end),
                          avg(case when ok=1 then settle_s end),
                          avg(case when ok=1 and inference_ms > 0 then inference_ms end),
                          avg(case when ok=1 and tok_per_s > 0 then tok_per_s end),
                          avg(case when ok=1 and open_s is not null then open_s end),
                          sum(coalesce(toploc, 0)),
                          sum(coalesce(cooperative, 0)),
                          sum(coalesce(gn, 0)),
                          sum(case when ok=1 then escrow_flop else 0 end),
                          sum(case when miner_paid_flop is not null then 1 else 0 end),
                          sum(coalesce(miner_paid_flop, 0)),
                          sum(case when burned_flop is not null then 1 else 0 end),
                          sum(coalesce(burned_flop, 0)),
                          max(ts)
                          from direct_probes where ts > ? group by miner, model''', (since,)).fetchall()
    miners = []
    for (m, mo, n, ok, graded, cor, w, s, inf_ms, tps, open_s, tl, coop, gn_sum,
         esc_sp, paid_cnt, paid_sp, burn_cnt, burn_sp, last) in rows:
        ok = ok or 0
        paid_val = round(paid_sp or 0, 4) if (paid_cnt or 0) > 0 else None
        burn_val = round(burn_sp or 0, 4) if (burn_cnt or 0) > 0 else None
        miners.append({
            'miner': m, 'model': mo, 'sessions': n, 'ok': ok,
            'graded': graded or 0, 'correct': cor or 0,
            'accuracy': round((cor or 0) / graded, 3) if graded else None,
            'success_rate': round(ok / n, 3) if n else None,
            'avg_wall_s': round(w, 1) if w else None,
            'avg_open_s': round(open_s, 1) if open_s is not None else None,
            'avg_settle_s': round(s, 1) if s else None,
            'avg_inference_ms': round(inf_ms) if inf_ms else None,
            'avg_tok_per_s': round(tps, 1) if tps else None,
            'toploc_count': tl or 0,
            'cooperative_count': coop or 0,
            'total_gn': round(gn_sum) if gn_sum else None,
            'escrow_spent': round(esc_sp or 0, 4),
            'miner_paid_flop': paid_val,
            'burned_flop': burn_val,
            'flop_spent': paid_val,
            'last_at': last,
        })
    miners.sort(key=lambda x: -(x['last_at'] or 0))

    recent = []
    for r in con.execute('''select ts, miner, model, task, escrow_flop, ok, correct, wall_s,
                            inference_ms, tok_per_s, open_s, settle_s, completion_tokens, finish_reason,
                            toploc, cooperative, gn, channel, settle_tx, chain_status, miner_paid_flop, burned_flop, error
                            from direct_probes where ts > ? order by ts desc limit 25''', (since,)):
        recent.append(dict(zip(
            ('ts', 'miner', 'model', 'task', 'escrow_flop', 'ok', 'correct', 'wall_s',
             'inference_ms', 'tok_per_s', 'open_s', 'settle_s', 'completion_tokens', 'finish_reason',
             'toploc', 'cooperative', 'gn', 'channel', 'settle_tx', 'chain_status', 'miner_paid_flop', 'burned_flop', 'error'), r)))

    tot = con.execute('''select count(*), sum(ok), count(distinct miner),
                         sum(case when correct is not null then 1 else 0 end),
                         sum(coalesce(correct, 0)),
                         avg(case when ok=1 and tok_per_s > 0 then tok_per_s end),
                         avg(case when ok=1 and inference_ms > 0 then inference_ms end),
                         sum(case when ok=1 then escrow_flop else 0 end),
                         sum(case when miner_paid_flop is not null then 1 else 0 end),
                         sum(coalesce(miner_paid_flop, 0)),
                         sum(case when burned_flop is not null then 1 else 0 end),
                         sum(coalesce(burned_flop, 0))
                         from direct_probes where ts > ?''', (since,)).fetchone()
    graded_tot = tot[3] or 0
    paid_tot = round(tot[9] or 0, 4) if (tot[8] or 0) > 0 else None
    burn_tot = round(tot[11] or 0, 4) if (tot[10] or 0) > 0 else None
    return {
        'window_s': window_s,
        'sessions': tot[0] or 0,
        'ok': tot[1] or 0,
        'unique_miners': tot[2] or 0,
        'graded': graded_tot,
        'correct': tot[4] or 0,
        'accuracy': round((tot[4] or 0) / graded_tot, 3) if graded_tot else None,
        'avg_tok_per_s': round(tot[5], 1) if tot[5] else None,
        'avg_inference_ms': round(tot[6]) if tot[6] else None,
        'escrow_spent': round(tot[7] or 0, 4),
        'miner_paid_flop': paid_tot,
        'burned_flop': burn_tot,
        'reconciled_paid_count': tot[8] or 0,
        'flop_spent': paid_tot,
        'miners': miners,
        'recent': recent,
        'policy': {'per_day': PER_DAY, 'min_session_flop': MIN_SESSION_FLOP, 'max_session_flop': MAX_SESSION_FLOP,
                   'daily_target_override': DAILY_TARGET_OVERRIDE, 'max_tokens': MAX_TOKENS,
                   'timeout_s': TIMEOUT_S, 'benchmarks': len(BENCHMARKS), 'validator_v': VALIDATOR_VERSION,
                   'catalogs': CATALOGS, 'relays': MINER_RELAYS, 'wallet': ADDRESS,
                   'note': 'Direct paid benchmark sessions to named miners, verified by the official FLOP SDK. '
                           'Auto-scales daily spend to consume faucet grants evenly across distinct miners; '
                           'expired channels auto-refunded.'}}


if __name__ == '__main__':
    sys.exit({'run': cmd_run, 'reconcile': cmd_reconcile, 'list': cmd_list}.get(
        (sys.argv[1:] or ['run'])[0], cmd_run)())
