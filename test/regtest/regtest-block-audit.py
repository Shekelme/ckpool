#!/usr/bin/env python3
"""Read-only coinbase and block audit for an isolated Regtest lab."""
import argparse
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess

LAB = Path.home() / "btc-regtest-lab"
CLI = LAB / "bitcoin-32.1/bin/bitcoin-cli"
GENESIS = "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206"
COMMIT_PREFIX = "6a24aa21a9ed"
DONATION_ADDRESS = "bcrt1qlk935ze2fsu86zjp395uvtegztrkaezawxx0wf"
SAT = Decimal(100_000_000)


def rpc(*args, raw=False):
    out = subprocess.check_output([
        str(CLI), "-regtest", f"-datadir={LAB / 'node-b'}",
        "-rpcconnect=127.0.0.1", "-rpcport=18453", "-rpcclienttimeout=5",
        *map(str, args)
    ], text=True, timeout=10).strip()
    if raw:
        return out
    return json.loads(out, parse_float=Decimal)


def sha256d(b):
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def root(hashes):
    items = list(hashes)
    if not items:
        raise ValueError("empty Merkle tree")
    while len(items) > 1:
        if len(items) % 2:
            items.append(items[-1])
        items = [sha256d(items[i]+items[i+1]) for i in range(0, len(items), 2)]
    return items[0]


def sats(v):
    value = Decimal(v)*SAT
    if value != value.to_integral_value():
        raise ValueError("non-integral satoshi amount")
    return int(value)


def coinbase_height(script):
    # Positive BIP34 heights in this test range are written as a direct push.
    data = bytes.fromhex(script)
    if not data or not 1 <= data[0] <= 5 or len(data) < data[0]+1:
        raise ValueError("invalid coinbase height push")
    n = data[1:1+data[0]]
    if n[-1] & 0x80:
        raise ValueError("negative coinbase height")
    return int.from_bytes(n, "little")


def check_block(height, expected_script, donation, donation_script=None):
    h = rpc("getblockhash", height, raw=True)
    b = rpc("getblock", h, 2)
    stats = rpc("getblockstats", h, '["subsidy","totalfee"]')
    txs = b["tx"]
    cb = txs[0]
    vin = cb["vin"][0]
    outputs = cb["vout"]
    total = sum(sats(v["value"]) for v in outputs)
    miner = sum(sats(v["value"]) for v in outputs
                if v["scriptPubKey"]["hex"] == expected_script)
    expected_total = stats["subsidy"] + stats["totalfee"]
    # CKPool computes optional donation using double and truncates to an
    # integer; a high-precision product is not an exact model of all C doubles.
    donation_sat = int(float(expected_total) / 100 * float(donation))
    payout_ok = (miner == expected_total - donation_sat and miner > 0)
    other_paid = [v for v in outputs if sats(v["value"]) > 0
                  and v["scriptPubKey"]["hex"] != expected_script]
    donation_ok = (not other_paid if donation == 0 else
                   len(other_paid) == 1 and sats(other_paid[0]["value"]) == donation_sat
                   and other_paid[0]["scriptPubKey"]["hex"] == donation_script)
    merkle = root(bytes.fromhex(t["txid"])[::-1] for t in txs)[::-1].hex()
    commits = [v["scriptPubKey"]["hex"] for v in outputs
               if v["scriptPubKey"]["hex"].startswith(COMMIT_PREFIX)
               and len(v["scriptPubKey"]["hex"]) >= 76]
    has_witness = any(t["hash"] != t["txid"] for t in txs)
    if commits:
        witness = vin.get("txinwitness", [])
        witness_ok = False
        if len(witness) == 1:
            reserved = bytes.fromhex(witness[0])
            if len(reserved) == 32:
                wr = root([bytes(32)] + [bytes.fromhex(t["hash"])[::-1] for t in txs[1:]])
                witness_ok = sha256d(wr+reserved).hex() == commits[-1][12:76]
    else:
        witness_ok = not has_witness
    checks = {
        "coinbase_height": coinbase_height(vin["coinbase"]) == height,
        "nonfinal_sequence": vin["sequence"] != 0xffffffff,
        "locktime": cb["locktime"] == height-1,
        "total_reward": total == expected_total,
        "miner_payout": payout_ok,
        "other_payouts": donation_ok,
        "merkle_root": merkle == b["merkleroot"],
        "witness_commitment": witness_ok,
    }
    # Compare persisted raw bytes against the block accepted by Core.
    copies = list((LAB/"logs").glob(f"pending-block-{height}-{h}.hex"))
    copies += list((LAB/"logs").glob(f"confirmed-block-{height}-{h}.hex"))
    if copies:
        accepted = bytes.fromhex(rpc("getblock", h, 0, raw=True))
        checks["saved_wire_block"] = all(bytes.fromhex(p.read_text()) == accepted for p in copies)
    print(f"\n=== {height} {h} ===")
    print(f"txs={len(txs)} subsidy={stats['subsidy']} fee={stats['totalfee']} "
          f"coinbase={total} miner={miner} sat")
    for v in outputs:
        spk = v["scriptPubKey"]
        print(f"  output {v['n']}: {sats(v['value'])} sat {spk.get('address', spk['hex'])}")
    for key, ok in checks.items():
        print(f"  {key:22} {'PASS' if ok else 'FAIL'}")
    if not copies:
        print("  saved_wire_block       NOT AVAILABLE")
    return all(checks.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=int, nargs="?", default=106)
    parser.add_argument("last", type=int, nargs="?", default=111)
    parser.add_argument("--config", type=Path, default=LAB / "ckpool-regtest.conf",
                        help="configuration used to mine the audited block(s)")
    args = parser.parse_args()
    if not 17 <= args.first <= args.last or args.last-args.first > 100:
        parser.error("use an audited Regtest range (maximum 101 blocks)")
    info = rpc("getblockchaininfo")
    if info["chain"] != "regtest" or rpc("getblockhash", 0, raw=True) != GENESIS:
        parser.error("refusing non-Regtest node")
    if info["blocks"] < args.last:
        parser.error(f"Core B only has height {info['blocks']}")
    addr = (LAB / "mining-address.txt").read_text().strip()
    valid = rpc("validateaddress", addr)
    if not valid.get("isvalid") or not addr.startswith("bcrt1"):
        parser.error("invalid lab mining address")
    config = json.loads(args.config.read_text(), parse_float=Decimal)
    raw_donation = config.get("donation", 2)
    configured = config.get("donation_address", DONATION_ADDRESS)
    # Mirror the documented policy, not the C implementation's internals.
    # Booleans and numeric strings are not JSON numbers.
    if isinstance(raw_donation, (int, Decimal)) and not isinstance(raw_donation, bool):
        donation = Decimal(raw_donation)
    else:
        donation = Decimal(-1)
    if not donation.is_finite() or (donation != 0 and not Decimal("0.1") <= donation <= Decimal("99.9")):
        print("Invalid configured donation percentage: expecting 2% and Regtest default")
        donation, configured = Decimal(2), DONATION_ADDRESS
    donation_script = None
    if donation > 0:
        if not isinstance(configured, str) or not configured or "\x00" in configured:
            donation, configured = Decimal(2), DONATION_ADDRESS
            print("Invalid configured recipient: expecting 2% and Regtest default")
        donation_info = rpc("validateaddress", configured)
        if not donation_info.get("isvalid"):
            print(f"Invalid configured recipient: expecting 2% and Regtest default {DONATION_ADDRESS}")
            donation = Decimal(2)
            donation_info = rpc("validateaddress", DONATION_ADDRESS)
        if not donation_info.get("isvalid"):
            parser.error("invalid expected Regtest default donation address")
        donation_script = donation_info["scriptPubKey"]
        if donation_script == valid["scriptPubKey"]:
            parser.error("miner and donation addresses coincide; audit needs separate handling")
    print(f"Regtest B, expected address: {addr}; expected effective donation: {donation}%")
    print("All monetary amounts are satoshis. Historical blocks compared with current lab configuration.")
    ok = True
    for height in range(args.first, args.last+1):
        try:
            ok = check_block(height, valid["scriptPubKey"], donation, donation_script) and ok
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
            print(f"Height {height}: ERROR: {e}")
            ok = False
    print("\nRESULT:", "PASS" if ok else "REVIEW REQUIRED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
