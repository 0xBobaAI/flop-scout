// Reconcile and refund expired open/pendingAck compute channels on FLOP Testnet.
// Invoked via /opt/flop-cli/run-refund.sh as user flopcli:
//   node refund-expired.mjs <0x-channel-id> [<0x-channel-id> ...]
// Outputs a single JSON object on stdout.
import { readFileSync } from "node:fs";

const GENESIS = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800";
const RPC = process.env.FLOP_TESTNET_RPC_URL || "wss://testnet.flop.network";
const KEYSTORE_PATH = "/opt/flop-cli/scout-testnet.json";
const PASS_PATH = "/opt/flop-cli/.ks-pass";
const BUFFER_BLOCKS = 30;
const MAX_FEE_RATIO = 0.5; // refuse if tx fee > 50% of escrow

const ids = process.argv.slice(2).filter(x => /^0x[0-9a-f]{64}$/i.test(x));
if (!ids.length) {
  console.log(JSON.stringify({ ok: true, results: [] }));
  process.exit(0);
}

const { ApiPromise, WsProvider } = await import("/opt/flop-cli/app/node_modules/@polkadot/api/index.js");
const { Keyring } = await import("/opt/flop-cli/app/node_modules/@polkadot/keyring/index.js");
const { cryptoWaitReady } = await import("/opt/flop-cli/app/node_modules/@polkadot/util-crypto/index.js");

await cryptoWaitReady();
const ksJson = JSON.parse(readFileSync(KEYSTORE_PATH, "utf8"));
const pass = readFileSync(PASS_PATH, "utf8").trim();
const pair = new Keyring({ type: "sr25519", ss58Format: 42 }).addFromJson(ksJson);
pair.decodePkcs8(pass);

const api = await ApiPromise.create({ provider: new WsProvider(RPC), noInitWarn: true });
try {
  const chainGenesis = api.genesisHash.toHex().toLowerCase();
  if (chainGenesis !== GENESIS) {
    throw new Error(`genesis mismatch: ${chainGenesis}`);
  }
  const finHash = await api.rpc.chain.getFinalizedHead();
  const finBlock = (await api.rpc.chain.getHeader(finHash)).number.toNumber();

  const results = [];
  for (const cid of ids) {
    const raw = await api.query.computeChannel.channels(cid);
    if (raw.isNone) {
      results.push({ channel: cid, action: "already_closed" });
      continue;
    }
    const ch = raw.toJSON();
    const stateObj = ch.state && typeof ch.state === "object" ? ch.state : { [String(ch.state)]: null };
    const stateKey = Object.keys(stateObj)[0] || "";
    const escrowBig = BigInt(ch.escrow || 0);
    const escrowFlop = Number(escrowBig) / 1e18;
    const openedAt = Number(ch.openedAt || 0);
    const maxDur = Number(ch.sla?.maxDuration || 1200);

    let call = null;
    if (stateKey.toLowerCase() === "open") {
      if (finBlock <= openedAt + maxDur + BUFFER_BLOCKS) {
        results.push({ channel: cid, action: "not_expired", finBlock, deadline: openedAt + maxDur });
        continue;
      }
      call = api.tx.computeChannel.timeout(cid);
    } else if (stateKey.toLowerCase() === "pendingack") {
      const ackDeadline = Number(stateObj[stateKey]?.ackDeadline || stateObj[stateKey] || (openedAt + 300));
      if (finBlock <= ackDeadline + BUFFER_BLOCKS) {
        results.push({ channel: cid, action: "not_expired", finBlock, deadline: ackDeadline });
        continue;
      }
      call = api.tx.computeChannel.expireForceOpen(cid);
    } else {
      results.push({ channel: cid, action: "skip_state", state: stateKey });
      continue;
    }

    const info = await call.paymentInfo(pair.address);
    const feeBig = BigInt(info.partialFee.toString());
    const feeFlop = Number(feeBig) / 1e18;
    if (escrowBig > 0n && Number(feeBig) > Number(escrowBig) * MAX_FEE_RATIO) {
      results.push({ channel: cid, action: "fee_too_high", feeFlop, escrowFlop });
      continue;
    }

    // Check free balance before submitting so low gas never aborts the whole batch.
    const acct = await api.query.system.account(pair.address);
    const freeBig = BigInt(acct.data.free.toString());
    if (freeBig < feeBig) {
      results.push({
        channel: cid,
        action: "insufficient_balance_for_fee",
        freeFlop: Number((Number(freeBig) / 1e18).toFixed(6)),
        feeFlop: Number(feeFlop.toFixed(6)),
        escrowFlop,
      });
      continue;
    }

    try {
      const txRes = await new Promise((resolve, reject) => {
        let unsub = null;
        const timer = setTimeout(() => {
          if (unsub) unsub();
          reject(new Error("tx_finalization_timeout"));
        }, 90_000);
        call.signAndSend(pair, ({ status, dispatchError, txHash }) => {
          if (status.isFinalized) {
            clearTimeout(timer);
            if (unsub) unsub();
            if (dispatchError) {
              let errStr = dispatchError.toString();
              if (dispatchError.isModule) {
                const dec = api.registry.findMetaError(dispatchError.asModule);
                errStr = `${dec.section}.${dec.name}`;
              }
              resolve({ ok: false, txHash: txHash.toHex(), error: errStr });
            } else {
              resolve({ ok: true, txHash: txHash.toHex() });
            }
          }
        }).then(u => { unsub = u; }).catch(err => {
          clearTimeout(timer);
          reject(err);
        });
      });

      results.push({
        channel: cid,
        action: txRes.ok ? "refunded" : "dispatch_error",
        escrowFlop,
        feeFlop: Number(feeFlop.toFixed(6)),
        ...txRes,
      });
    } catch (err) {
      results.push({
        channel: cid,
        action: "submit_error",
        escrowFlop,
        feeFlop: Number(feeFlop.toFixed(6)),
        error: err instanceof Error ? err.message : String(err),
      });
    }
  }

  console.log(JSON.stringify({ ok: true, finalizedBlock: finBlock, address: pair.address, results }));
} finally {
  await api.disconnect();
}
