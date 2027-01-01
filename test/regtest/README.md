# Isolated SV1 recovery lab

Only use disposable Regtest nodes. These tools have fixed paths/ports and are
not production software. They use Python 3 standard library only. Core 32.1
and the fork built with Cap'n Proto mining IPC are required. Follow the
upstream build instructions (`./autogen.sh`, `./configure`, `make`) after
installing build dependencies and initializing submodules. Verify signed
Bitcoin Core release checksums independently. Do not run the mainnet installer
for this lab.

## Layout

Use a fresh `~/btc-regtest-lab` directory with the extracted, verified
`bitcoin-32.1` distribution, a build of this fork at `ckpool/`, these four
Python scripts at the lab root, and the following structure.

| Node | RPC | P2P | Function |
| --- | --- | --- | --- |
| A | 18443 | 18444 | primary, Mining IPC `run/mining-a.sock` |
| B | 18453 | 18454 | backup JSON-RPC |
| C | 18463 | 18464 | observer, never configured in CKPool |
| CKPool | — | 19333 (Stratum) | loopback only |

Set up configs in a fresh directory, as your unprivileged user. The example
below generates a random RPC password rather than shipping a real credential.
It is a reconstructed setup recipe from the lab layout; rerun validation on
a fresh clone before relying on it.

```bash
cd ~/btc-regtest-lab
python3 - <<'PY'
import json, secrets
from pathlib import Path
from os import chmod
root = Path.cwd()
ports = {'a': (18443, 18444), 'b': (18453, 18454), 'c': (18463, 18464)}
password = secrets.token_hex(32)
for name, (rpc, p2p) in ports.items():
    node = root / ('node-' + name)
    node.mkdir(mode=0o700, exist_ok=False)
    lines = ['regtest=1', 'server=1', 'listen=1', 'discover=0',
             'dnsseed=0', 'listenonion=0', '[regtest]',
             f'rpcport={rpc}', 'rpcbind=127.0.0.1', f'port={p2p}',
             f'bind=127.0.0.1:{p2p}', 'rpcuser=lab', f'rpcpassword={password}',
             'fallbackfee=0.0002']
    lines += [f'addnode=127.0.0.1:{p}' for other, (_, p) in ports.items() if other != name]
    conf = node / 'bitcoin.conf'
    conf.write_text('\n'.join(lines)+'\n')
    chmod(conf, 0o600)
for name in ['logs', 'run/ckpool']:
    (root/name).mkdir(parents=True, mode=0o700)
conf = root/'ckpool-regtest.conf'
conf.write_text(json.dumps({
    'btcd': [{'url':f'127.0.0.1:{ports[n][0]}', 'auth':'lab',
              'pass':password, 'notify':False} for n in ('a','b')],
    'ipcmining':str(root/'run/mining-a.sock'),
    'serverurl':['127.0.0.1:19333'], 'logdir':str(root/'logs'),
    'donation':0, 'mindiff':1, 'startdiff':1000000, 'highdiff':1000000,
    'update_interval':30, 'blockpoll':100
}, indent=2)+'\n')
chmod(conf, 0o600)
PY
LAB="$HOME/btc-regtest-lab"
BIN="$LAB/bitcoin-32.1/bin"
"$BIN/bitcoin" -m node -datadir="$LAB/node-a" -ipcbind="unix:$LAB/run/mining-a.sock" -daemonwait
for n in b c; do
    "$BIN/bitcoin" -m node -datadir="$LAB/node-$n" -daemonwait
done
"$BIN/bitcoin-cli" -datadir="$LAB/node-a" -named createwallet wallet_name=lab load_on_startup=true
"$BIN/bitcoin-cli" -datadir="$LAB/node-a" -rpcwallet=lab getnewaddress "" bech32 > "$LAB/mining-address.txt"
"$BIN/bitcoin-cli" -datadir="$LAB/node-a" generatetoaddress 105 "$(cat "$LAB/mining-address.txt")"
```

Check all three nodes show `chain=regtest`, identical tips and height 105.
Restart wallet loading using `-named loadwallet filename=lab load_on_startup=true`
if required. In a separate terminal:

```bash
cd ~/btc-regtest-lab
./ckpool/src/ckpool -B -l 6 -n ckpool-regtest -s "$PWD/run/ckpool" -c "$PWD/ckpool-regtest.conf"
```

Wait for a generated IPC template before mining. Stop the foreground process
with Ctrl+C.

## Scenarios

- `python3 regtest-miner.py --self-test`, then `python3 regtest-miner.py`:
  check A/B/C have the same candidate hash, not merely a successful Stratum
  share reply.
- Run `python3 regtest-miner.py --hold`. In another terminal stop A
  (`"$BIN/bitcoin-cli" -datadir="$LAB/node-a" stop`), press Enter in miner.
  Verify B/C same hash; inspect `logs/ckpool-regtest.log` for cached IPC fallback.
- Restore A and restart CKPool, wait for an IPC job. Hold another candidate,
  stop A and B, submit, and verify pending file and SHA256 checksum.
  Stop CKPool; run `python3 regtest-block-replay-0.3.py --watch`.
  Start B, check B/C accept without CKPool, then start A and check archive/queue.
- For a controlled reboot, run Replay as a user systemd service (below).
  Generate pending file while both A/B stopped, checksum it, reboot test
  machine, verify checksum and service before starting any nodes. Start C
  and B, verify both tips, then A. Use no manual submitblock.
- Reorg scenario: isolate C with `setnetworkactive false`, mine one CKPool
  candidate on A/B, generate two competing blocks on C, reconnect C. Verify
  all active tips match and previous block reports negative confirmations.
- Load test: with all nodes up and wallet loaded,
  `python3 regtest-load.py prepare --count 2400 --outputs 10`; mine the fan-out
  using CKPool, then `python3 regtest-load.py fill`. Wait for an updated IPC
  template. Hold candidate and stop A; submit; confirm B/C hash, size, tx
  count and weight. Run `python3 regtest-block-audit.py HEIGHT HEIGHT` on
  confirmed blocks. A fresh manifest is exclusive; use a fresh lab for a
  separate load campaign.

The audit tool checks coinbase height, sequence, locktime, expected reward,
payout scripts, Merkle root, witness commitment, and raw saved candidate
bytes if available. It compares current configuration to historical blocks;
do not change percentage/address between mining and auditing.

To enable Replay at boot, create
`~/.config/systemd/user/regtest-block-replay.service`:

```ini
[Unit]
Description=Bitcoin Regtest Block Replay

[Service]
Type=simple
WorkingDirectory=%h/btc-regtest-lab
ExecStart=/usr/bin/python3 %h/btc-regtest-lab/regtest-block-replay-0.3.py --watch
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

Run `systemctl --user daemon-reload`,
`systemctl --user enable regtest-block-replay.service`, and
`sudo loginctl enable-linger "$USER"` on the disposable lab host.
Run `systemctl --user start regtest-block-replay.service` for normal tests,
or leave it stopped until reboot for the reboot test. Never run two Replay
instances for the same spool. Stop/disable the service before dismantling
the lab.
