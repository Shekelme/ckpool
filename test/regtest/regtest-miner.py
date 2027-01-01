#!/usr/bin/env python3
"""One-shot SV1 miner for our isolated CKPool Regtest lab.

The proof of work is computed from the actual received job with SHA256d.
There is no modification of Core or CKPool and no direct block submission.
Only the fixed local test Stratum endpoint and test node data directories
are used. No external packages or GPU are needed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import socket
import struct
import subprocess
import time

LAB = Path.home() / "btc-regtest-lab"
HOST, PORT = "127.0.0.1", 19333
DIFF1 = 0xFFFF << (8 * (0x1D - 3))
REGTEST_BITS = "207fffff"


def sha256d(data):
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def compact_target(bits):
    n = int(bits, 16)
    exponent, mantissa = n >> 24, n & 0x7FFFFF
    if n & 0x800000 or not mantissa or not 3 <= exponent <= 32:
        raise ValueError(f"Invalid compact target: {bits}")
    return mantissa << (8 * (exponent - 3))


def flip_words(raw):
    if len(raw) % 4:
        raise ValueError("Not a whole sequence of 32-bit words")
    return b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))


def make_header(version, prevhash, merkle_root, ntime, bits, nonce):
    return (struct.pack("<I", int(version, 16)) +
            flip_words(bytes.fromhex(prevhash)) +
            merkle_root +
            struct.pack("<III", int(ntime, 16), int(bits, 16), nonce))


def self_test():
    # The actual Regtest genesis header; use known consensus constants.
    merkle = bytes.fromhex(
        "4a5e1e4baab89f3a32518a88c31bc87f618f76673e2cc77ab2127b7afdeda33b"
    )[::-1]
    header = make_header("00000001", "00" * 32, merkle,
                         f"{1296688602:08x}", REGTEST_BITS, 2)
    assert len(header) == 80
    assert sha256d(header)[::-1].hex() == (
        "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206")
    assert compact_target(REGTEST_BITS) == 0x7FFFFF << 232
    known = bytes(range(32))
    stratum_prev = flip_words(known[::-1])
    assert flip_words(stratum_prev)[::-1] == known
    print("Self-test OK: Regtest genesis hash, compact target, byte order.")


def rpc(node, *args):
    out = subprocess.check_output([
        str(LAB / "bitcoin-32.1/bin/bitcoin-cli"),
        "-regtest", f"-datadir={LAB / ('node-' + node)}", *args
    ], text=True, timeout=8)
    return json.loads(out)


class Stratum:
    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile("rb")
        self.job = None
        self.difficulty = None

    def send(self, ident, method, params):
        message = {"id": ident, "method": method, "params": params}
        self.sock.sendall((json.dumps(message) + "\n").encode())

    def recv(self):
        raw = self.reader.readline(2 * 1024 * 1024 + 1)
        if not raw:
            raise ConnectionError("CKPool disconnected")
        if len(raw) > 2 * 1024 * 1024 or not raw.endswith(b"\n"):
            raise ValueError("Invalid Stratum line")
        msg = json.loads(raw)
        if msg.get("method") == "mining.notify":
            self.job = msg["params"]
        elif msg.get("method") == "mining.set_difficulty":
            self.difficulty = msg["params"][0]
        return msg

    def wait_result(self, ident):
        while True:
            msg = self.recv()
            if msg.get("id") == ident:
                return msg


def solve(job, extranonce1, extranonce2_size):
    job_id, prevhash, cb1, cb2, branches, version, bits, ntime, clean = job
    if bits.lower() != REGTEST_BITS:
        raise ValueError(f"Unexpected nBits {bits}; refusing non-lab work")
    if len(bytes.fromhex(prevhash)) != 32:
        raise ValueError("Invalid parent hash")
    if not 2 <= extranonce2_size <= 8:
        raise ValueError("Unsupported extranonce2 size")
    # Random extranonce2 even across repeated invocations.
    import secrets
    extranonce2 = secrets.token_hex(extranonce2_size)
    coinbase = bytes.fromhex(cb1 + extranonce1 + extranonce2 + cb2)
    merkle = sha256d(coinbase)
    for branch in branches:
        branch_bytes = bytes.fromhex(branch)
        if len(branch_bytes) != 32:
            raise ValueError("Invalid merkle branch")
        merkle = sha256d(merkle + branch_bytes)
    target = compact_target(bits)
    header_prefix = make_header(version, prevhash, merkle, ntime, bits, 0)[:76]
    for nonce in range(1_000_000):
        header = header_prefix + struct.pack("<I", nonce)
        digest = sha256d(header)
        h = int.from_bytes(digest, "little")
        if h <= target:
            return dict(job_id=job_id, parent=flip_words(bytes.fromhex(prevhash))[::-1].hex(),
                        extranonce2=extranonce2, nonce=f"{nonce:08x}", ntime=ntime,
                        bits=bits, target=f"{target:064x}",
                        block_hash=digest[::-1].hex(), header=header.hex(),
                        coinbase_txid=sha256d(coinbase)[::-1].hex(),
                        network_pow_valid=True, meets_diff1=(h <= DIFF1),
                        actual_difficulty=DIFF1/max(1,h), hashes=nonce+1)
    raise RuntimeError("No Regtest candidate found in bounded search")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--hold", action="store_true",
                        help="Wait for Enter after solving; test faults before submission")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    info = rpc("a", "getblockchaininfo")
    if info["chain"] != "regtest" or info["bits"] != REGTEST_BITS:
        raise RuntimeError("Node A is not the expected Regtest chain")
    addr = (LAB / "mining-address.txt").read_text().strip()
    if not addr.startswith("bcrt1") or not rpc("a", "validateaddress", addr)["isvalid"]:
        raise RuntimeError("Invalid Regtest payout address")
    worker = addr + ".lab-cpu"
    with socket.create_connection((HOST, PORT), timeout=5) as sock:
        sock.settimeout(65)
        session = Stratum(sock)
        session.send(1, "mining.subscribe", ["regtest-lab/0.1"])
        subscription = session.wait_result(1)
        if not subscription.get("result") or subscription.get("error"):
            raise RuntimeError(f"Subscription failed: {subscription}")
        _, enonce1, enonce2_size = subscription["result"]
        # Solo CKPool must send a personalized coinbase after authorization.
        session.job = None
        session.send(2, "mining.authorize", [worker, "x"])
        authorization = session.wait_result(2)
        print("Authorization:", json.dumps(authorization), flush=True)
        if authorization.get("result") is not True:
            raise RuntimeError("Worker rejected")
        while session.job is None:
            session.recv()
        job = session.job
        print("Stratum assigned difficulty:", session.difficulty, flush=True)
        result = solve(job, enonce1, enonce2_size)
        if result["parent"] != info["bestblockhash"]:
            raise RuntimeError("Job parent differs from initial Core tip; rerun")
        result["expected_height"] = info["blocks"] + 1
        print("Candidate:", json.dumps(result, indent=2), flush=True)
        if args.hold:
            input("Candidate ready. Press Enter to submit the exact same job: ")
        session.send(3, "mining.submit", [
            worker, result["job_id"], result["extranonce2"],
            result["ntime"], result["nonce"]
        ])
        response = session.wait_result(3)
        print("mining.submit reply:", json.dumps(response), flush=True)
    time.sleep(2)
    for node in ("a", "b", "c"):
        try:
            now = rpc(node, "getblockchaininfo")
            print(f"Core {node.upper()}: height={now['blocks']} "
                  f"tip={now['bestblockhash']} "
                  f"candidate_is_tip={now['bestblockhash']==result['block_hash']}")
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            print(f"Core {node.upper()}: unavailable ({type(e).__name__})")


if __name__ == "__main__":
    main()
