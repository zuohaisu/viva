//! Optional #214 synthetic-only consumer of the installed SDK's socket v1.
//! No dependency on a sibling checkout, canonical store access, observation
//! append, identity selection, fallback binding, or daemon shutdown.
use super::ExecutionBinding;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs::File,
    io::{self, BufRead, BufReader, Read, Write},
    os::{
        fd::FromRawFd,
        unix::{
            fs::{FileTypeExt, MetadataExt},
            net::UnixStream,
            process::CommandExt,
        },
    },
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::Mutex,
    time::{Duration, Instant},
};

const FRAME: usize = 256 * 1024;
const FD_ENV: &str = "VIVA_SYNTHETIC_READER_FD";
const READ: &str = "getContext";
const INVALID: &str = "invalid synthetic runtime response";
type R<T> = io::Result<T>;
fn require(ok: bool, message: &'static str) -> R<()> {
    if ok {
        Ok(())
    } else {
        Err(io::Error::other(message))
    }
}
fn hex(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}
fn label(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
}

// A server-launch-time snapshot, never serialized, logged or inherited by a
// pane. The task id is canonical in BOTH hosts. branch_id is an explicit
// Runtime task branch, not an inference from the current Git checkout.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    member_id: String,
    task_id: String,
    individual_id: String,
    profile_id: String,
    namespace: String,
    source_namespace: String,
    branch_id: String,
    directory: PathBuf,
    node: PathBuf,
    service_cli: PathBuf,
    token: String,
}
impl Config {
    fn from_fd(fd: i32) -> R<Self> {
        require(
            fd >= 3 && unsafe { libc::fcntl(fd, libc::F_GETFD) } >= 0,
            "invalid reader descriptor",
        )?;
        // SAFETY: the operator transferred this open descriptor to the host at launch.
        let file = unsafe { File::from_raw_fd(fd) };
        let st = file.metadata()?;
        require(
            st.is_file()
                && st.nlink() == 0
                && st.uid() == unsafe { libc::geteuid() }
                && st.mode() & 0o077 == 0
                && st.len() <= 8192,
            "expected an unlinked private configuration file",
        )?;
        let mut data = Vec::new();
        file.take(8193).read_to_end(&mut data)?;
        require(data.len() <= 8192, "reader configuration too large")?;
        let c: Self = serde_json::from_slice(&data)
            .map_err(|_| io::Error::other("invalid reader configuration"))?;
        require(
            [
                &c.member_id,
                &c.task_id,
                &c.individual_id,
                &c.namespace,
                &c.source_namespace,
                &c.branch_id,
                &c.profile_id,
            ]
            .into_iter()
            .all(|s| label(s))
                && c.namespace != c.source_namespace
                && c.profile_id.starts_with("fixture-")
                && hex(&c.token)
                && c.directory.is_absolute()
                && c.node.is_absolute()
                && c.service_cli.is_absolute(),
            "invalid synthetic mapping or launcher",
        )?;
        Ok(c)
    }
}
pub(super) struct Reader {
    cfg: Config,
    connection: Mutex<Option<Wire>>,
}
impl Reader {
    pub(super) fn from_host_descriptor() -> Option<Self> {
        let raw = std::env::var_os(FD_ENV)?;
        // SAFETY: single-threaded native server startup, before any pane/worker.
        unsafe { std::env::remove_var(FD_ENV) };
        match raw
            .to_str()
            .and_then(|s| s.parse().ok())
            .and_then(|fd| Config::from_fd(fd).ok())
        {
            Some(cfg) => Some(Self {
                cfg,
                connection: Mutex::new(None),
            }),
            None => {
                eprintln!("synthetic reader configuration refused; continuing without it");
                None
            }
        }
    }
    pub(super) fn maps(&self, b: &ExecutionBinding) -> bool {
        self.cfg.member_id == b.member_id.as_str() && self.cfg.task_id == b.task_id.as_str()
    }
    pub(super) fn recall(&self, b: &ExecutionBinding, query: &str) -> R<Value> {
        require(
            !query.trim().is_empty() && query.len() <= 4096,
            "expected a bounded query",
        )?;
        let mut slot = self
            .connection
            .try_lock()
            .map_err(|_| io::Error::other("synthetic reader busy"))?;
        let deadline = Instant::now() + Duration::from_secs(5);
        if slot.is_none() {
            *slot = Some(Wire::connect(&self.cfg, deadline)?);
        }
        let wire = slot.as_mut().expect("just connected");
        wire.deadline = deadline;
        let answer = wire.lookup(&self.cfg, b.execution_id.as_str(), query);
        // Disconnect on uncertainty; do not automatically replay a round.
        if answer.is_err() {
            *slot = None;
        }
        answer
    }
}
struct Wire {
    io: BufReader<UnixStream>,
    deadline: Instant,
    instance_id: String,
}
fn private(path: &Path, dir: bool) -> R<()> {
    let st = path.symlink_metadata()?;
    require(
        st.uid() == unsafe { libc::geteuid() }
            && st.mode() & 0o077 == 0
            && if dir {
                st.is_dir()
            } else {
                st.file_type().is_socket()
            },
        "unsafe synthetic runtime endpoint",
    )
}
impl Wire {
    fn connect(c: &Config, deadline: Instant) -> R<Self> {
        let root = c.directory.canonicalize()?;
        private(&root, true)?;
        let path = root.join("runtime.sock");
        let mut started = false;
        let stream = loop {
            require(Instant::now() < deadline, "synthetic runtime not ready")?;
            match private(&path, false).and_then(|()| UnixStream::connect(&path)) {
                Ok(s) => break s,
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
                    ) =>
                {
                    if !started {
                        // The installed service, not Viva, owns the startup lease.
                        let mut child = Command::new(&c.node)
                            .arg(&c.service_cli)
                            .arg(&root)
                            .env_clear()
                            .current_dir(&root)
                            .process_group(0)
                            .stdin(Stdio::null())
                            .stdout(Stdio::null())
                            .stderr(Stdio::null())
                            .spawn()
                            .map_err(|_| io::Error::other("synthetic service launch failed"))?;
                        std::thread::spawn(move || {
                            let _ = child.wait();
                        });
                        started = true;
                    }
                    std::thread::sleep(Duration::from_millis(25));
                }
                Err(e) => return Err(e),
            }
        };
        let mut w = Self {
            io: BufReader::new(stream),
            deadline,
            instance_id: String::new(),
        };
        let hello = w.rpc("hello", json!({"profileId":c.profile_id,"protocol":1}))?;
        let instance = hello["instanceId"]
            .as_str()
            .filter(|s| label(s))
            .ok_or_else(|| io::Error::other(INVALID))?;
        require(
            hello["protocol"] == 1
                && hello["profileId"] == c.profile_id
                && hello["capabilities"] == json!([READ, "appendObservations"]),
            "incompatible synthetic runtime",
        )?;
        require(
            w.rpc("authenticate", json!({"token":c.token}))?["capabilities"] == json!([READ]),
            "expected a read-only runtime grant",
        )?;
        require(w.rpc("ping", Value::Null)? == instance, INVALID)?;
        w.instance_id = instance.into();
        Ok(w)
    }
    fn remaining(&self) -> R<Duration> {
        self.deadline
            .checked_duration_since(Instant::now())
            .filter(|d| !d.is_zero())
            .ok_or_else(|| io::Error::other("synthetic runtime timeout"))
    }
    fn rpc(&mut self, method: &str, params: Value) -> R<Value> {
        let bytes = serde_json::to_vec(&json!({"method":method,"params":params}))?;
        require(bytes.len() <= FRAME, "request too large")?;
        self.io
            .get_ref()
            .set_write_timeout(Some(self.remaining()?))?;
        self.io.get_mut().write_all(&bytes)?;
        self.io.get_mut().write_all(b"\n")?;
        let mut out = Vec::new();
        loop {
            self.io
                .get_ref()
                .set_read_timeout(Some(self.remaining()?))?;
            let buf = self.io.fill_buf()?;
            require(!buf.is_empty(), "synthetic runtime disconnected")?;
            let lf = buf.iter().position(|b| *b == b'\n');
            let n = lf.unwrap_or(buf.len());
            require(out.len() + n <= FRAME, INVALID)?;
            out.extend_from_slice(&buf[..n]);
            self.io.consume(n + usize::from(lf.is_some()));
            if lf.is_some() {
                break;
            }
        }
        let reply: Value = serde_json::from_slice(&out).map_err(|_| io::Error::other(INVALID))?;
        let fields = reply.as_object().ok_or_else(|| io::Error::other(INVALID))?;
        if fields.len() == 2 && reply["ok"] == true {
            return reply
                .get("result")
                .cloned()
                .ok_or_else(|| io::Error::other(INVALID));
        }
        require(
            fields.len() == 3 && reply["ok"] == false && reply["message"].is_string(),
            INVALID,
        )?;
        // No service-provided message or data in errors/logs.
        let code = reply["code"]
            .as_str()
            .filter(|s| s.len() <= 48 && s.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'))
            .unwrap_or("INVALID_RESPONSE");
        Err(io::Error::other(format!("synthetic runtime: {code}")))
    }
    fn lookup(&mut self, c: &Config, session: &str, query: &str) -> R<Value> {
        let list = self.rpc("listIndividuals", Value::Null)?;
        let only = list["candidates"]
            .as_array()
            .filter(|a| a.len() == 1)
            .ok_or_else(|| io::Error::other("expected one authorized individual"))?;
        require(
            only[0]["individualId"] == c.individual_id
                && list["current"] == c.individual_id
                && list.get("creationSlot") == Some(&Value::Null),
            "synthetic individual not selected",
        )?;
        let route = self.rpc(
            "beginRound",
            json!({
                "namespace": c.namespace, "sessionId": session, "taskId": c.task_id,
                "branchId": c.branch_id, "roundId": uuid::Uuid::new_v4().to_string()
            }),
        )?;
        require(
            route["status"] == "bound"
                && route["individualId"] == c.individual_id
                && route["capabilities"] == json!([READ])
                && ["commitVersion", "individualVersion", "recallVersion"]
                    .iter()
                    .all(|field| route[*field].as_str().is_some_and(hex)),
            "synthetic session not bound",
        )?;
        let handle = route["handle"]
            .as_str()
            .filter(|s| hex(s))
            .ok_or_else(|| io::Error::other(INVALID))?;
        let result: R<Value> = (|| {
            let retrieved = self.rpc(
                "getMemoryContext",
                json!({
                    "handle": handle, "query": query,
                    "budget": {"encoding":"rules", "maxChars":10000, "maxEntries":20},
                    "options": {"history":true, "primacy":false, "recency":false}
                }),
            )?;
            require(
                retrieved["context"]["individualId"] == c.individual_id
                    && retrieved["section"] == "self-runtime:individual"
                    && retrieved["context"]["individualVersion"] == route["individualVersion"]
                    && retrieved["recallVersion"] == route["recallVersion"]
                    && retrieved["delivery"] == "unobserved"
                    && retrieved["commitVersion"] == route["commitVersion"]
                    && retrieved["deliveryRef"].as_str().is_some_and(hex),
                INVALID,
            )?;
            let keys = retrieved["retrieval"]["historicalSources"]
                .as_array()
                .filter(|a| a.len() <= 10)
                .ok_or_else(|| io::Error::other(INVALID))?;
            let mut sources = Vec::new();
            for key in keys {
                let k = key
                    .as_str()
                    .filter(|s| hex(s))
                    .ok_or_else(|| io::Error::other(INVALID))?;
                let row = self.rpc("readMemorySource", json!({"handle":handle,"key":k}))?;
                if let Some(source) = dsh_input(&row, k, &c.individual_id, &c.source_namespace)? {
                    sources.push(source);
                }
            }
            Ok(json!({
                "sessionId": session, "taskId": c.task_id, "branchId": c.branch_id,
                "namespace": c.namespace, "individualId": c.individual_id,
                "instanceId": self.instance_id, "deliveryRef": retrieved["deliveryRef"],
                "sources": sources, "modelUse": "unverified"
            }))
        })();
        let closed = self.rpc("finishRound", json!({"handle":handle}));
        let result = result?;
        require(closed? == Value::Null, INVALID)?;
        Ok(result)
    }
}
fn dsh_input(row: &Value, key: &str, individual: &str, namespace: &str) -> R<Option<Value>> {
    require(
        row["schema"] == "experience/1"
            && row["individualId"] == individual
            && row["mode"] == "simulated",
        INVALID,
    )?;
    if row["namespace"] != namespace
        || row["host"] != "deepseek-harness"
        || row["kind"] != "input"
        || row["trust"] != "host_observed"
    {
        return Ok(None);
    }
    let session = row["sessionId"]
        .as_str()
        .filter(|s| label(s))
        .ok_or_else(|| io::Error::other(INVALID))?;
    let text = row["text"]
        .as_str()
        .filter(|s| !s.trim().is_empty() && s.len() <= 16000)
        .ok_or_else(|| io::Error::other(INVALID))?;
    let parse = |v: &Value| -> R<Value> {
        serde_json::from_str(v.as_str().ok_or_else(|| io::Error::other(INVALID))?)
            .map_err(|_| io::Error::other(INVALID))
    };
    let reference = parse(&row["transcriptRef"])?;
    let seq = reference["seq"]
        .as_u64()
        .ok_or_else(|| io::Error::other(INVALID))?;
    let event = json!([session, seq]).to_string();
    // DSH's source key hashes this canonical eventId/namespace pair.
    let address = json!({"eventId":event,"namespace":namespace}).to_string();
    require(
        row["eventId"] == event
            && key == format!("{:x}", Sha256::digest(address.as_bytes()))
            && parse(&reference["transcript"])?
                == json!({"namespace":namespace,"sessionId":session}),
        "synthetic source provenance mismatch",
    )?;
    Ok(Some(json!({
        "key": key, "namespace": namespace, "sessionId": session, "seq": seq,
        "text": text, "transcriptRef": row["transcriptRef"]
    })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_misattribution_and_returns_only_observed_dsh_input() {
        let key = "4635063ddd0e04fad699aaad39d5676e8f5a4c7b7c53f1642f173aef7067cbdc";
        let mut row = json!({
            "schema":"experience/1", "individualId":"isolated-individual", "mode":"simulated",
            "host":"deepseek-harness", "kind":"input", "trust":"host_observed", "text":"quoted source",
            "namespace":"app-a", "sessionId":"synthetic-dsh-214", "eventId":"[\"synthetic-dsh-214\",5]",
            "transcriptRef":json!({"seq":5, "transcript":json!({"namespace":"app-a","sessionId":"synthetic-dsh-214"}).to_string()}).to_string()
        });
        let read = |r: &Value| dsh_input(r, key, "isolated-individual", "app-a");
        assert_eq!(read(&row).unwrap().unwrap()["text"], "quoted source");
        assert!(dsh_input(&row, key, "unmapped", "app-a").is_err());
        assert!(
            dsh_input(&row, key, "isolated-individual", "app-b")
                .unwrap()
                .is_none()
        );
        row["trust"] = json!("model_report");
        assert!(read(&row).unwrap().is_none());
        row["trust"] = json!("host_observed");
        row["transcriptRef"] = json!("{\"seq\":6,\"transcript\":\"{}\"}");
        assert!(read(&row).is_err());
    }

    #[test]
    fn v1_reply_is_bounded_strict_and_does_not_echo_messages() {
        fn reply(bytes: Vec<u8>) -> R<Value> {
            let (client, mut server) = UnixStream::pair()?;
            let peer = std::thread::spawn(move || {
                let mut request = String::new();
                BufReader::new(&server).read_line(&mut request).unwrap();
                assert_eq!(
                    serde_json::from_str::<Value>(&request).unwrap(),
                    json!({"method":"ping","params":null})
                );
                let _ = server.write_all(&bytes);
            });
            let mut wire = Wire {
                io: BufReader::new(client),
                deadline: Instant::now() + Duration::from_secs(2),
                instance_id: String::new(),
            };
            let result = wire.rpc("ping", Value::Null);
            drop(wire);
            peer.join().unwrap();
            result
        }
        assert_eq!(
            reply(b"{\"ok\":true,\"result\":\"id\"}\n".to_vec()).unwrap(),
            "id"
        );
        for invalid in [
            vec![b'x'; FRAME + 1],
            vec![0xff, b'\n'],
            b"{\"ok\":true,\"result\":1,\"extra\":1}\n".to_vec(),
        ] {
            assert!(reply(invalid).is_err());
        }
        let refused = reply(
            b"{\"ok\":false,\"code\":\"FORBIDDEN\",\"message\":\"private detail\"}\n".to_vec(),
        );
        assert_eq!(
            refused.unwrap_err().to_string(),
            "synthetic runtime: FORBIDDEN"
        );
    }
}
