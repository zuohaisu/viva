# Reproduce #214 (local synthetic fixtures only)

`pilot.py` drives **two host binaries**, not two SDK test clients: stock DSH's `sdk-minimal` JSON-RPC host loads the released-profile plugin entry from a local tarball; a source-built Viva Herdr server dispatches a fresh shell harness which calls `viva runtime member synthetic-recall QUERY`. There is no automatic prompt injection. The DSH provider is scripted, not a model. The small JS fixture operator provisions an empty Runtime and separately checks protocol refusals; it does not produce the positive observation or perform Viva's read.

## Inputs

Use Node 24.11.1 / npm 11.6.2, pnpm 10.33.0, Python 3 and a native Viva build toolchain (tested: Intel macOS, Rust 1.96.1, Zig 0.16.0). Start from the PR worktree; use read-only committed sibling sources and an **empty private staging directory**. `SM` / `DSH` below are paths to authorized git repositories **containing the specified commits**. `PNPM_JS` is the absolute path to the installed pnpm 10.33.0 `bin/pnpm.cjs`. Do not point these commands at a user/production DSH install or profile.

```sh
umask 077
S=$(mktemp -d /tmp/v214-build-XXXXXX)
mkdir "$S/sm" "$S/dsh" "$S/home" "$S/out" "$S/stock"
git -C "$SM" archive 17a8ee074ebbd0e0007f0cdc3f2868dd28d86d28 | tar -x -C "$S/sm"
git -C "$DSH" archive 0995e677d7b00546774b1f2de9978d444b5ecdcc | tar -x -C "$S/dsh"
N=$(command -v node)
# Build once; both hosts use the exact same installation of this archive.
(cd "$S/sm/container" && export HOME="$S/home" && npm ci --ignore-scripts --no-audit --no-fund && npm run build && (
  # npm tar headers retain file modes. Normalize only build inputs/output
  # inside the private staging parent; profiles/credentials stay 0700/0600.
  umask 022; chmod 644 runtime-sdk/package.json; npm run pack:runtime-sdk -- "$S/out"
))
(cd "$S/dsh" && HOME="$S/home" npm pack --offline --ignore-scripts --pack-destination "$S/out")
(cd "$S/stock" && HOME="$S/home" npm install --save-exact --ignore-scripts --no-audit --no-fund @deepseek-ai/dsh@0.2.2-rc.5 @deepseek-harness-tui/dsh-tui@0.20.2)
# Or supply the equivalent existing private stock test installation as --stock.
export ZIG=/absolute/path/to/zig-0.16.0
cargo +1.96.1 build --locked -p viva --features herdr-runtime --bin viva --example synthetic_reader_fixture
python3 tooling/herdr-integration/self-runtime/pilot.py \
  --viva target/debug/viva --viva-fixture target/debug/examples/synthetic_reader_fixture \
  --stock "$S/stock" --plugin "$S/out/dsh-ai-soul-0.2.1-rc.2.tgz" \
  --sdk "$S/out/self-model-runtime-sdk-0.2.0.tgz" --dist "$S/sm/container/dist" \
  --provider "$S/dsh/experiments/self-runtime/single-tui-provider.mjs" \
  --node "$N" --pnpm "$PNPM_JS"
```

The pilot rejects a different SDK, plugin or provider digest. SDK `0.2.0` from the commit above is `33bf929f24129349005cdca5b3c8c7871a7fc5db493c0908ecb72f8b19a526a3`; the older #426 stock-TUI run used a **different** `0.2.0` build. Neither bundle is published by this test. Runtime, DSH data, credentials, workspace, HOME and Viva DB are created afresh under a private temporary root. The positive path never edits a receipt or transcript. Denial tests explicitly expire/revoke **fixture grants** after dispatch. Keep generated data private; stdout is a small synthetic evidence packet.

## What the pilot checks

- Two cold launch contenders run the installed SDK service in the same profile. A wrapper barriers the Viva launcher and `observe.cjs` records the DSH SDK launch and its actual `hello` response (not an observer client's handshake). One service PID survives. Compare both instance IDs to the later fresh Execution result.
- DSH's root session admits one input through `synthetic-single`, flushes its transcript, and obtains a durable receipt. Check the generated context hash, admitted transcript section and actual scripted provider request independently. Compare exact input text, key, namespace, session, sequence and raw `transcriptRef` against Viva's returned JSON. Closing/reopening DSH and resuming the same session yields the same receipt and unchanged canonical events.
- Detach and reattach real Viva TUI processes while the scripted execution remains alive; close DSH and read again, then close Viva and read again in DSH. Also exercise default-off and rejected-token startup/reattach. Denied Viva calls have no source output, service launch or authorized member effect. Runtime-only negative checks are reported separately.

## Host seam / limits

Only the explicitly provisioned native server consumes `VIVA_SYNTHETIC_READER_FD`: a one-shot, private, unlinked regular file, positioned at offset zero, containing at most 8192 bytes of JSON. See `cfg` and `boot()` in `pilot.py` for the exact launch contract. The descriptor is consumed/closed before starting workers; no secret in argv, environment values, logs, or SQLite. The operator supplies the absolute Node/installed service paths, one member/individual mapping, two distinct namespaces, a shared **canonical Viva task ID**, a fixed Runtime task branch and a `getContext`-only Runtime grant. An absent/bad descriptor disables the reader, not Viva. `beginRound` / `finishRound` can create Runtime routing metadata; Viva cannot append experiences, select an individual or govern it. Static `bindSession` is refused (`ROUND_REQUIRED`) on this profile; there is no mode downgrade.

The query is the **only** caller-controlled Runtime input. Herdr checks the socket peer, canonical running Execution, credential, member and exact currently live grant (`synthetic_memory_read`), then rechecks before returning. Sources are quoted data, never directives. No copying to Viva's memory store, no model-use claim, no release/installation/update path. This is a cooperative, same-OS-user synthetic pilot, not an OS sandbox against malicious code with arbitrary filesystem/process access. The service remains local and owns its startup lease and idle shutdown. This test does not exercise the DSH GUI/TUI, a real model, user data, crash recovery or cross-device operation.
