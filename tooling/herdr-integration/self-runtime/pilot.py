#!/usr/bin/env python3
"""Run #214 using private fixture artifacts; see README.md beside this file."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pty
import select
import shlex
import sqlite3
import struct
import subprocess as sp
import sys
import tempfile
import termios
import threading
import time
from queue import Queue

HERE = Path(__file__).resolve().parent
SDK_SHA = "33bf929f24129349005cdca5b3c8c7871a7fc5db493c0908ecb72f8b19a526a3"
IND = "isolated-individual"
MARKER = "synthetic ledger ORCHID214: blue folder, shelf seven."
QUERY = "ORCHID214"
SOURCE = "synthetic-dsh-214"


def wait(f, why, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = f()
        if r:
            return r
        time.sleep(0.03)
    raise AssertionError("timeout: " + why)


def rows(p):
    return [json.loads(s) for s in p.read_text().splitlines()] if p.exists() else []


def cli(args, env, cwd):
    return sp.run(
        list(map(str, args)), env=env, cwd=cwd, check=True, capture_output=True, text=True, timeout=45
    ).stdout


class Dsh:
    def __init__(self, root, a, env, access, slot):
        self.audit = root / (slot + ".jsonl")
        self.log = (root / (slot + ".stderr")).open("wb")
        self.p = sp.Popen(
            [
                a.node,
                a.stock / "node_modules/@deepseek-ai/dsh/lib/bin.js",
                "--profile",
                "sdk-minimal",
                "--patch",
                root / "overlay.yml",
            ],
            env={
                **env,
                "DSH_HOME": str(root / "dsh"),
                "DSH_AGENTS_HOME": str(root / "agents"),
                "DSH_DIST": str(a.stock),
                "AUDIT": str(self.audit),
                "PILOT_PROFILE": str(root / "fixture"),
                "DSH_SOUL_SELF_RUNTIME_TOKEN": access["a"]["token"],
                "NODE_OPTIONS": f"--require={HERE}/observe.cjs",
            },
            cwd=root / "workspace",
            stdin=sp.PIPE,
            stdout=sp.PIPE,
            stderr=self.log,
            text=True,
        )
        self.q = Queue()

        def pump():
            for line in self.p.stdout:
                try:
                    self.q.put(json.loads(line))
                except ValueError:
                    pass
            self.q.put(None)

        threading.Thread(target=pump, daemon=True).start()
        self.idx = 0

    def rpc(self, method, **params):
        self.idx += 1
        self.p.stdin.write(
            json.dumps(dict(jsonrpc="2.0", id=self.idx, method=method, params=params)) + "\n"
        )
        self.p.stdin.flush()
        while True:
            r = self.q.get(timeout=15)
            assert r is not None, (f"DSH exited: {method}", Path(self.log.name).read_text()[-1800:])
            if r.get("id") == self.idx:
                assert "error" not in r, (method, r.get("error"))
                return r.get("result")

    def close(self):
        self.p.stdin.close()
        try:
            self.p.wait(timeout=3)
        except sp.TimeoutExpired:
            self.p.terminate()
            self.p.wait(timeout=5)
        self.log.close()

    def turn(self, sid, text):
        self.rpc("session/prompt", sessionId=sid, contentBlocks=[dict(type="text", text=text)])
        self.rpc("session/wait", sessionId=sid)

        def captured():
            audit = rows(self.audit)
            assert not any(r["type"] == "failure" for r in audit), "DSH capture or admission failed"
            return (
                any(
                    r["type"] == "receipt"
                    and r["payload"]["sessionId"] == sid
                    and r["payload"]["type"] == "user/message"
                    for r in audit
                )
                and audit
            )

        return wait(captured, "durable DSH user receipt")


def detach(binary, env, root):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
    p = sp.Popen(
        [binary], cwd=root, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True
    )
    os.close(slave)
    try:
        frame = bytearray()

        def drain(seconds):
            until = time.monotonic() + seconds
            while time.monotonic() < until and select.select([master], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                frame.extend(chunk)

        # A mode-setting escape is not a ready frame. Drain the PTY while
        # attaching AND detaching, otherwise final paints can block on stdout.
        until = time.monotonic() + 2
        while time.monotonic() < until:
            drain(0.1)
        assert p.poll() is None and b"\x1b[" in frame
        os.write(master, b"\x02")
        time.sleep(0.08)
        os.write(master, b"q")
        while p.poll() is None and time.monotonic() < until + 8:
            drain(0.1)
        assert p.poll() == 0, ("TUI did not detach", frame[-500:])
    finally:
        os.close(master)
        if p.poll() is None:
            p.kill()
            p.wait(timeout=5)


def pilot(root, a):
    home = root / "home"
    home.mkdir()
    vh = root / "viva"
    work = root / "workspace"
    work.mkdir()
    (root / "host-state").mkdir()
    (root / "bin").mkdir()
    for path, digest in [
        (a.sdk, SDK_SHA),
        (a.plugin, "3ef337464617e09d3e631c0ebd22bb12cf4e34b85ae1fff855de1d6c714c1530"),
        (a.provider, "069b8e96f6e6d636a2892e50059ce7411d1d0d37c2600a8ec9dc9dd074bb4c04"),
    ]:
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, f"wrong build: {path.name}"
    assert (
        json.loads((a.stock / "node_modules/@deepseek-ai/dsh/package.json").read_text())["version"]
        == "0.2.2-rc.5"
    )
    env = {
        "HOME": str(home),
        "PATH": f"{root}/bin:{a.node.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "SHELL": "/bin/sh",
        "TERM": "xterm-256color",
        "VIVA_HOME": str(vh),
    }
    pnpm = root / "bin/pnpm"
    pnpm.write_text("#!/bin/sh\nexec " + shlex.join([str(a.node), str(a.pnpm)]) + ' "$@"\n')
    pnpm.chmod(0o700)
    cli(
        [
            a.node,
            a.stock / "node_modules/@deepseek-ai/dsh/lib/bin.js",
            "plugin",
            "--profile",
            "sdk-minimal",
            "add",
            "--offline",
            a.plugin,
            a.sdk,
        ],
        {
            **env,
            "DSH_HOME": str(root / "dsh"),
            "npm_config_registry": "http://127.0.0.1:9",
            "COREPACK_ENABLE_NETWORK": "0",
        },
        work,
    )

    def v(*argv):
        return cli([a.viva, *argv], env, work)

    # Issue narrow grants through Viva Core, not by editing an action list.
    seed = json.loads(cli([a.viva_fixture, vh], env, work))
    task, reader, good = seed["task"], seed["member"], seed["good"]
    db = sqlite3.connect(vh / "viva.db")

    def fixture(op, *args):
        return cli([a.node, HERE / "fixture.mjs", op, root, a.dist, task, *args], env, work)

    fixture("seed")
    access = json.loads((root / "access.json").read_text())
    sock = root / "fixture/runtime.sock"
    wait(lambda: not sock.exists(), "provisioning service idle exit")
    # Barrier only around the two *launchers*. Both contenders execute the real
    # service from the one installed package; no substitutions on the wire.
    wrapper = root / "bin/reader-node"
    wrapper.write_text(f"""#!/bin/sh
set -eu
echo $$ > {root}/viva-launch
i=0
while ! /usr/bin/grep -qs '"type":"launcher"' {root}/first.jsonl; do i=$((i+1)); [ "$i" -lt 400 ]; /bin/sleep .01; done
exec {shlex.quote(str(a.node))} "$@"
""")
    wrapper.chmod(0o700)
    cfg = dict(
        member_id=reader,
        task_id=task,
        individual_id=IND,
        profile_id=access["b"]["profileId"],
        namespace="app-b",
        source_namespace="app-a",
        branch_id="main",
        directory=str(root / "fixture"),
        node=str(wrapper),
        service_cli=str(
            root
            / "dsh/profiles/sdk-minimal/node_modules/@self-model/runtime-sdk/dist/local-runtime/service-cli.js"
        ),
        token=access["b"]["token"],
    )
    ds_cfg = dict(
        mode="synthetic-single",
        profileId=cfg["profile_id"],
        namespace="app-a",
        taskId=task,
        branchId="main",
        runtimeDir=str(root / "fixture"),
        hostStateDir=str(root / "host-state"),
    )
    disabled = [
        "llm-deepseek",
        "session-log-deepseek",
        "plugin-package-inventory-deepseek",
        "deepseek-llm-api-extensions",
        "persistent-bash",
        "persistent-pwsh",
        "tool-fs",
        "tool-working-directory",
    ]
    (root / "overlay.yml").write_text(
        "".join(f"- id: {i}\n  disabled: true\n" for i in disabled)
        + f"- id: ai-soul\n  config:\n    selfRuntime: {json.dumps(ds_cfg)}\n- insert:\n    - id: synthetic-fixture\n      name: {json.dumps(str(a.provider))}\n"
    )
    runtime = vh / "runtime/workbench"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "config.toml").write_text(
        "[terminal]\ndefault_shell = '/bin/sh'\nshell_mode = 'non_login'\n[update]\nversion_check = false\nmanifest_check = false\n"
    )

    def launch(tag, mid=reader, g=good, hold=False, gate=False, task_id=task, presented=None):
        out = work / (tag + ".json")
        err = work / (tag + ".err")
        done = work / (tag + ".done")
        cmd = (
            shlex.join([str(a.viva), "runtime", "member", "synthetic-recall", QUERY])
            + f" > {out} 2> {err}; echo $? > {done}; "
        )
        if presented:
            cmd = "VIVA_GRANT_ID=" + shlex.quote(presented) + " " + cmd
        if gate:
            cmd = f"touch {work}/{tag}.ready; while [ ! -e {work}/{tag}.go ]; do sleep .05; done; " + cmd
        if hold:
            cmd += f"while [ ! -e {work}/release ]; do sleep .1; done; "
        cmd += "exit 0"
        return json.loads(
            v(
                "dispatch",
                "--task",
                task_id,
                "--member",
                mid,
                "--grant",
                g,
                "--request-key",
                tag,
                "--cwd",
                str(work),
                "--",
                "/bin/sh",
                "-c",
                cmd,
            )
        )

    def result(tag, deny=None):
        wait(
            lambda: (work / (tag + ".done")).exists() and (work / (tag + ".done")).stat().st_size,
            "member response: " + tag,
        )
        code = int((work / (tag + ".done")).read_text())
        err = (work / (tag + ".err")).read_text()
        raw = (work / (tag + ".json")).read_text()
        if deny:
            assert code and deny in err and not raw, (tag, code, err)
            return
        assert code == 0, (tag, code, err)
        return json.loads(raw)

    def boot(config):
        with tempfile.TemporaryFile(dir=root) as fd, (root / "viva.log").open("ab") as log:
            e = env.copy()
            fds = ()
            if config:
                fd.write(json.dumps(config).encode())
                fd.flush()
                fd.seek(0)
                e["VIVA_SYNTHETIC_READER_FD"] = str(fd.fileno())
                fds = (fd.fileno(),)
            p = sp.Popen(
                [a.viva, "runtime", "server"],
                cwd=work,
                env=e,
                pass_fds=fds,
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=log,
                start_new_session=True,
            )
        try:
            wait(lambda: (runtime / "herdr.sock").exists(), "Viva server socket")
        except BaseException:
            if p.poll() is None:
                p.terminate()
                p.wait(timeout=5)
            raise
        return p

    def stop(p):
        if p.poll() is None:
            try:
                v("shutdown")
                p.wait(timeout=8)
            finally:
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=5)

    def dsh(slot):
        h = Dsh(root, a, env, access, slot)
        try:
            h.rpc(
                "initialize",
                cwd=str(work),
                provider="synthetic-fixture",
                model="scripted",
                maxTokens=128,
            )
        except BaseException:
            h.close()
            print(Path(h.log.name).read_text()[-1800:], file=sys.stderr)
            raise
        return h

    with contextlib.ExitStack() as scopes:
        bare = boot(None)
        scopes.callback(stop, bare)
        launch("off")
        result("off", "not configured")
        detach(a.viva, env, work)
        detach(a.viva, env, work)
        stop(bare)
        host = boot(cfg)
        scopes.callback(stop, host)
        launch("limited", g=seed["limited"])
        result("limited", "live_grant_refused")
        launch("substituted", g=seed["limited"], presented=good)
        result("substituted", "synthetic_reader_wrong_execution_grant")
        launch("other", mid=seed["other"], g=seed["otherGrant"])
        result("other", "synthetic_reader_unmapped")
        launch("other-task", task_id=seed["otherTask"], g=seed["otherTaskGrant"])
        result("other-task", "synthetic_reader_unmapped")
        assert not sock.exists()
        for invalid in ["revoked", "expired"]:
            g = seed[invalid]
            launch(invalid, g=g, gate=True)
            wait((work / (invalid + ".ready")).exists, invalid + " process")
            if invalid == "revoked":
                db.execute("update grants set status='revoked' where grant_id=?", (g,))
            else:
                db.execute("update grants set expires_at='2000-01-01T00:00:00Z' where grant_id=?", (g,))
            db.commit()
            (work / (invalid + ".go")).touch()
            result(invalid, "live_grant_refused")
            assert not sock.exists()
        assert not (root / "viva-launch").exists(), "denied reads must not start the service"
        h = dsh("first")
        scopes.callback(lambda: h.close() if h.p.poll() is None else None)
        launch("cold")
        wait((root / "viva-launch").exists, "Viva cold launcher")
        audit = h.turn(SOURCE, MARKER)
        first = result("cold")
        instance = first["instanceId"]
        assert [r["instanceId"] for r in audit if r["type"] == "hello"] == [instance]
        dp = next(r["pid"] for r in audit if r["type"] == "launcher")
        vp = int((root / "viva-launch").read_text())
        assert dp != vp

        def alive(pid):
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

        winner = wait(
            lambda: [pid for pid in (vp, dp) if alive(pid)] if alive(vp) != alive(dp) else None,
            "one live service contender",
        )
        receipts = [
            r["payload"]
            for r in audit
            if r["type"] == "receipt" and r["payload"]["type"] == "user/message"
        ]
        assert len(receipts) == 1
        receipt = receipts[0]
        key = receipt["receiptRef"].split(":")[-1]
        assert receipt["receiptRef"] == f"experience:{IND}:{key}"
        data = root / f"fixture/individuals/{IND}/events"
        event = json.loads((data / (key + ".json")).read_text())["event"]
        transcript = next((root / "dsh/sessions").rglob("session.v4.jsonl"))
        events = rows(transcript)
        assert events[0]["id"] == SOURCE
        ref = json.loads(event["transcriptRef"])
        seq = ref["seq"]
        assert json.loads(ref["transcript"]) == {"namespace": "app-a", "sessionId": SOURCE}
        assert (
            seq == receipt["seq"]
            and events[seq + 1]["seq"] == seq
            and events[seq + 1]["data"]["content"][0]["text"] == event["text"] == MARKER
        )
        generated = next(r["payload"] for r in audit if r["type"] == "generated")
        admission = next(r["payload"] for r in audit if r["type"] == "admission")
        section = next(
            s["text"]
            for s in events[1 + admission["admittedSeq"]]["data"]["source"]["sections"]
            if s["name"] == "self-runtime:individual"
        )
        assert (
            hashlib.sha256(section.encode()).hexdigest()
            == generated["hash"]
            == admission["contextHash"]
            == next(r["hash"] for r in audit if r["type"] == "provider")
        )
        execution = launch("fresh", hold=True)
        recall = result("fresh")
        source = dict(
            key=key,
            sessionId=SOURCE,
            seq=seq,
            namespace="app-a",
            text=MARKER,
            transcriptRef=event["transcriptRef"],
        )
        assert (
            recall["sessionId"] == execution["execution_id"] != first["sessionId"]
            and recall["taskId"] == task
            and recall["branchId"] == "main"
            and recall["sources"] == [source]
            and recall["instanceId"] == instance
        )
        for _ in range(2):
            detach(a.viva, env, work)
            os.kill(execution["pid"], 0)
            assert host.poll() is None
        (work / "release").touch()
        h.close()
        time.sleep(0.7)
        launch("after-dsh-exit")
        after = result("after-dsh-exit")
        assert after["instanceId"] == instance and after["sources"] == [source]
        before = {p.name: p.read_bytes() for p in data.glob("*.json")}
        replay = dsh("replay")
        scopes.callback(lambda: replay.close() if replay.p.poll() is None else None)
        replay.rpc("session/resume", sessionId=SOURCE)
        wait(lambda: any(r["type"] == "capture" for r in rows(replay.audit)), "DSH replay capture")
        repeated = [
            r["payload"]
            for r in rows(replay.audit)
            if r["type"] == "receipt" and r["payload"]["type"] == "user/message"
        ]
        assert repeated == receipts
        assert before == {p.name: p.read_bytes() for p in data.glob("*.json")}
        stop(host)
        time.sleep(0.7)
        replay.turn("synthetic-dsh-after-viva", "ORCHID214 recall")
        ar = rows(replay.audit)
        assert [r["instanceId"] for r in ar if r["type"] == "hello"] == [instance] and any(
            r["type"] == "provider"
            and any(s["key"] == key and s["text"] == MARKER for s in r["sources"])
            for r in ar
        )
        invalid_host = boot({**cfg, "token": "0" * 64})
        scopes.callback(stop, invalid_host)
        launch("bad-token")
        result("bad-token", "UNAUTHORIZED")
        detach(a.viva, env, work)
        detach(a.viva, env, work)
        stop(invalid_host)
        replay.close()
        negatives = json.loads(fixture("negatives", key))
        refusals = dict(
            db.execute(
                "select json_extract(payload,'$.reason'), count(*) from events where kind='native_member_effect_refused' group by 1"
            )
        )
        assert refusals == {
            "live_grant_refused": 3,
            "synthetic_reader_unmapped": 2,
            "synthetic_reader_wrong_execution_grant": 1,
        }
        assert (
            db.execute(
                "select count(*) from events where kind in ('native_member_dispatch_prepared','native_member_handoff','native_host_paused')"
            ).fetchone()[0]
            == 0
        )
        print(
            json.dumps(
                dict(
                    instanceId=instance,
                    competingLauncherPids=[vp, dp],
                    soleSurvivorPid=winner[0],
                    vivaRefusals=refusals,
                    invalidRuntimeToken="UNAUTHORIZED",
                    source=source,
                    receipt=receipt["receiptRef"],
                    replayIdentical=True,
                    readerExecution=execution["execution_id"],
                    taskId=task,
                    branch="main",
                    tuiDetachReattach=True,
                    survivedBothExits=True,
                    runtimeNegatives=negatives,
                    disabledPath="no service connection",
                    dshScriptReceived=True,
                    vivaScriptReceived=True,
                    modelUse="unverified",
                ),
                indent=2,
            )
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ["viva", "viva-fixture", "stock", "plugin", "sdk", "dist", "provider", "pnpm", "node"]:
        p.add_argument("--" + flag, type=lambda s: Path(s).resolve(strict=True), required=True)
    a = p.parse_args()
    if not __debug__:
        sys.exit("fixture assertions must be enabled (do not run python -O)")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="p214-", dir="/tmp") as temp:
        pilot(Path(temp).resolve(), a)
