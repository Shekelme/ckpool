#!/usr/bin/env python3
"""Build a large isolated Regtest mempool using only wallet 'lab' on Core A.

prepare: broadcast one fan-out transaction, storing its exact signed bytes.
fill: after that transaction is mined, spend its outputs independently.
No mainnet RPC, no third-party packages, no external addresses.
"""
import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import struct
import subprocess
import time

LAB = Path.home() / "btc-regtest-lab"
CLI = LAB / "bitcoin-32.1/bin/bitcoin-cli"
MANIFEST = LAB / "regtest-load-manifest.json"
GENESIS = "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206"
VALUE = 100_000  # sat per funded output
FEE_RATE = 3     # conservative sat/vbyte estimate
SAT = Decimal(100_000_000)


def rpc(method, *args, wallet=False, stdin=None, raw=False):
    cmd = [str(CLI), "-regtest", f"-datadir={LAB / 'node-a'}",
           "-rpcconnect=127.0.0.1", "-rpcport=18443", "-rpcclienttimeout=30"]
    if wallet:
        cmd.append("-rpcwallet=lab")
    if stdin is not None:
        cmd.append("-stdin")
    cmd.extend((method, *map(str, args)))
    p = subprocess.run(cmd, input=stdin, text=True, capture_output=True, timeout=40)
    if p.returncode:
        # CLI's stderr could include configuration details. Only display
        # the RPC method and error code, not the command or credentials.
        import re
        match = re.search(r"error code:\s*(-?\d+)", p.stderr)
        msg = re.search(r"error message:\s*([^\r\n]+)", p.stderr)
        detail = (msg.group(1)[:200] if msg else "RPC unavailable")
        raise RuntimeError(f"{method}: {match.group(1) if match else ''} {detail}")
    out = p.stdout.strip()
    if raw:
        return out
    if not out:
        return None
    try:
        return json.loads(out, parse_float=Decimal)
    except ValueError:
        return out


def sats(value):
    n = Decimal(value)*SAT
    if n != n.to_integral_value():
        raise ValueError("non-integral satoshi amount")
    return int(n)


def compact(n):
    if n < 0:
        raise ValueError("negative compact size")
    if n < 253:
        return bytes([n])
    if n <= 0xffff:
        return b"\xfd" + struct.pack("<H", n)
    if n <= 0xffffffff:
        return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)


def raw_tx(txid, vout, amounts, script):
    if any(v < 546 for v in amounts):
        raise ValueError("unsafe test output amount")
    prev = bytes.fromhex(txid)
    if len(prev) != 32:
        raise ValueError("invalid input txid")
    # Unsigned non-witness serialization; Core wallet adds the actual
    # scriptSig/witness and signs. Repeated outputs are consensus-valid.
    return (struct.pack("<I", 2) + compact(1) + prev[::-1] +
            struct.pack("<I", vout) + b"\x00" + struct.pack("<I", 0xfffffffd) +
            compact(len(amounts)) +
            b"".join(struct.pack("<Q", v) + compact(len(script)) + script
                     for v in amounts) + struct.pack("<I", 0)).hex()


def verify_lab():
    if rpc("getblockchaininfo")["chain"] != "regtest":
        raise RuntimeError("Not Regtest")
    if rpc("getblockhash", 0, raw=True) != GENESIS:
        raise RuntimeError("Wrong genesis")
    if rpc("getwalletinfo", wallet=True)["walletname"] != "lab":
        raise RuntimeError("Wrong wallet")
    addr = (LAB / "mining-address.txt").read_text().strip()
    if not addr.startswith("bcrt1"):
        raise RuntimeError("Wrong lab address")
    info = rpc("getaddressinfo", addr, wallet=True)
    if not info.get("ismine") or not info.get("solvable"):
        raise RuntimeError("Lab address not owned by wallet")
    script = bytes.fromhex(info["scriptPubKey"])
    if len(script) != 22 or script[:2] != b"\x00\x14":
        raise RuntimeError("Expected existing P2WPKH lab address")
    return script


def sign(unsigned):
    signed = rpc("signrawtransactionwithwallet", wallet=True, stdin=unsigned+"\n")
    if not signed.get("complete"):
        raise RuntimeError("Wallet could not sign all inputs")
    return signed["hex"]


def test_accept(signed):
    ans = rpc("testmempoolaccept", stdin=json.dumps([signed])+"\n")[0]
    if not ans.get("allowed"):
        raise RuntimeError("Mempool rejected candidate: " + str(ans.get("reject-reason", "unknown")))
    return ans


def write_manifest(record):
    # Exclusive creation: never overwrite the existing test campaign.
    fd = os.open(MANIFEST, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(record, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())


def prepare(script, count, outputs):
    if MANIFEST.exists():
        raise RuntimeError(f"{MANIFEST.name} already exists; use fill after confirming fan-out")
    utxos = rpc("listunspent", 1, wallet=True)
    fee = FEE_RATE * (200 + (count+1)*(9+len(script)))
    need = count*VALUE + fee + 10_000
    candidates = [u for u in utxos if u.get("spendable") and u.get("safe", True)
                  and sats(u["amount"]) >= need]
    if not candidates:
        raise RuntimeError("Not enough matured test funds in a single wallet UTXO")
    u = min(candidates, key=lambda x:sats(x["amount"]))
    change = sats(u["amount"]) - count*VALUE - fee
    unsigned = raw_tx(u["txid"], u["vout"], [VALUE]*count + [change], script)
    signed = sign(unsigned)
    decoded = rpc("decoderawtransaction", stdin=signed+"\n")
    if decoded["weight"] > 400_000:
        raise RuntimeError("Fan-out exceeds standard transaction weight")
    test_accept(signed)
    record = {"schema":1,"txid":decoded["txid"],"count":count,"outputs_per_spend":outputs,
              "value":VALUE,"script":script.hex(),"funding_hex":signed}
    write_manifest(record)
    result = rpc("sendrawtransaction", stdin=signed+"\n", raw=True)
    if result != record["txid"]:
        raise RuntimeError("Unexpected fan-out transaction id")
    print(f"Fan-out: {result}")
    print(f"Funded outputs: {count}; vsize: {decoded['vsize']} vB; fee: {fee} sat")
    print("Mine one block using CKPool, then run fill.")


def fill(script):
    record = json.loads(MANIFEST.read_text())
    n, k = record["count"], record["outputs_per_spend"]
    if (record.get("schema") != 1 or record.get("script") != script.hex()
        or record.get("value") != VALUE or not 1 <= n <= 2500 or not 1 <= k <= 12):
        raise RuntimeError("Invalid manifest or changed mining address")
    txid = record["txid"]
    funding = rpc("gettransaction", txid, wallet=True)
    if funding["confirmations"] < 1:
        raise RuntimeError("Fan-out must first be included in the active chain")
    decoded = rpc("decoderawtransaction", stdin=funding["hex"]+"\n")
    if decoded["txid"] != txid or len(decoded["vout"]) != n+1:
        raise RuntimeError("Fan-out transaction mismatch")
    for v in decoded["vout"][:n]:
        if sats(v["value"]) != VALUE or v["scriptPubKey"]["hex"] != script.hex():
            raise RuntimeError("Fan-out output mismatch")
    fee = FEE_RATE*(100 + k*(9+len(script)))
    each, remainder = divmod(VALUE-fee, k)
    amounts = [each]*k
    amounts[-1] += remainder
    submitted = skipped = 0
    start = time.monotonic()
    for i in range(n):
        live = rpc("gettxout", txid, i, "true")
        if live is None:
            skipped += 1
            continue
        if sats(live["value"]) != VALUE or live["scriptPubKey"]["hex"] != script.hex():
            raise RuntimeError(f"Unexpected UTXO {i}")
        signed = sign(raw_tx(txid, i, amounts, script))
        if submitted == 0:
            test_accept(signed)
        rpc("sendrawtransaction", stdin=signed+"\n", raw=True)
        submitted += 1
        if submitted % 100 == 0:
            print(f"{submitted} submitted; {skipped} previously spent; {time.monotonic()-start:.1f}s", flush=True)
    mp = rpc("getmempoolinfo")
    print(f"Submitted {submitted}; already spent {skipped}; elapsed {time.monotonic()-start:.1f}s")
    print(f"Mempool transactions: {mp['size']}; virtual bytes: {mp['bytes']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare","fill"])
    parser.add_argument("--count", type=int, default=2400)
    parser.add_argument("--outputs", type=int, default=10)
    args = parser.parse_args()
    if not 1 <= args.count <= 2500 or not 1 <= args.outputs <= 12:
        parser.error("count 1..2500; outputs 1..12")
    script = verify_lab()
    if args.action == "prepare":
        prepare(script,args.count,args.outputs)
    else:
        fill(script)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
        raise SystemExit(f"ERROR: {e}")
