# Test accounts and keys

Every credential this devnet uses, and which component uses it.

> **TEST-ONLY CREDENTIALS.** Every private key, mnemonic, BLS secret and JWT in this repository is public and well known. Never use any of them on a network that holds value.

[🔙 back to the README](../README.md)

---

**All of these are public test values. Never reuse them.**

| Role | Address | Private key |
|---|---|---|
| rbuilder coinbase (Anvil #0) | `0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266` | `0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80` |
| workload sender #1 | `0x70997970C51812dc3A010C7d01b50e0d17dc79C8` | `0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d` |
| workload sender #2 | `0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC` | `0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a` |
| workload sender #3 | `0x90F79bf6EB2c4f870365E785982E1f101E93b906` | `0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6` |
| workload sender #4 | `0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65` | `0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a` |
| workload sender #5 | `0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc` | `0x8b3a350cf5c34c9194ca85829a2df0ec3153be0318b5e2d3348e872092edffba` |
| workload sender #6 | `0x976EA74026E726554dB657fA54763abd0C3a0aa9` | `0x92db14e403b83dfe3df233f83dfa3a0d7096f21ca9b0d6d6b8d88b2b4ec1564e` |
| workload sender #7 | `0x14dC79964da2C08b23698B3D3cc7Ca32193d9955` | `0x4bbbf85ce3377467afe5d46f804f221813b2bb87f24d81f60f1fcdbf7cbf4356` |
| **reserved** -- manual tx (`send-test-tx.sh`, smoke test) | `0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f` | `0xdbda1821b80551c9d65939329250298aa3472ba22feea921c0cf5d620ea67b97` |
| **reserved** -- manual bundle (`send-test-bundle.sh`) | `0xa0Ee7A142d267C1f36714E4a8F75612F20a79720` | `0x2a871d0798f97d79848a013d4936a73bf4cc922c825d33c1cf7073dff6d409c6` |
| validator fee recipient | `0x000000000000000000000000000000000000F33D` | *(none -- deliberately unspendable, so proposer payouts are obvious)* |

The workload generator uses senders #1–#7 only. Accounts #8 and #9 are reserved for manual submissions so `scripts/send-test-*.sh` and the smoke test can never race the generator for a nonce. All ten, plus 21 accounts derived from the validator mnemonic, are prefunded in genesis.

Other test-only secrets:

| Purpose | Value |
|---|---|
| rbuilder BLS (bid signing) | secret `5eae315483f028b5cdd5d1090ff0c7618b18737ea9bf3c35047189db22835c48` → pubkey `0xa1885d66bef164889a2e35845c3b626545d7b0e513efe335e97c3a45e534013fa3bc38c3b7e6143695aecc4872ac52c4` |
| relay BLS | secret `0x607a11b45a7219cc61a3d9c5fd08c7eebd602a6a19a977f8d3771d5711a550f2` → pubkey `0xa55c1285d84ba83a5ad26420cd5ad3091e49c55a813eee651cd467db38a8c8e63192f47955e9376f6b42f6d190571cb5` |
| Engine API JWT | `0x2a2a…2a` (`DEVNET_JWT_SECRET`) |
| validator mnemonic | ethpandaops default 24-word devnet mnemonic (`DEVNET_VALIDATOR_MNEMONIC`) |

The rbuilder BLS secret is rbuilder's own published `BLSBlockSigner::test_signer()` value; the relay pubkey was derived with `py_ecc`'s `G2ProofOfPossession.SkToPk`.
