//! Test operator for tooling/herdr-integration/self-runtime/pilot.py. Only
//! creates a NEW fixture home. Never opens or edits an existing Viva home.
use serde_json::json;
use std::path::PathBuf;
use viva::{
    authority::{AuthorityEngine, GrantMode},
    foundation::{ids::utc_now, paths, store::Store},
    members::{MemberBinding, MemberRegistry},
    tasks::TaskRegistry,
};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let home = PathBuf::from(
        std::env::args_os()
            .nth(1)
            .ok_or("supply a new fixture directory")?,
    );
    std::fs::create_dir(&home)?; // atomic refusal if already present
    paths::ensure_private_dir(&home)?;
    let store = Store::open(&paths::database_path(&home), viva::server::migrations())?;
    let registry = MemberRegistry::new(&store);
    let member = |name: &str| -> viva::foundation::error::Result<_> {
        let id = registry.register(name)?.member_id;
        registry.set_binding(&MemberBinding {
            member_id: id.clone(),
            role: "fixture".into(),
            model_binding: "fixture:script".into(),
            tools: vec!["script".into()],
            updated_at: utc_now(),
        })?;
        Ok(id)
    };
    let reader = member("Synthetic reader")?;
    let other = member("Unmapped fixture")?;
    let tasks = TaskRegistry::new(&store);
    let task = tasks
        .create_task("Synthetic shared read", vec![], None, None, None)?
        .task_id;
    let other_task = tasks
        .create_task("Not mapped", vec![], None, None, None)?
        .task_id;
    let authority = AuthorityEngine::new(&store);
    let grant = |m, t, read| -> viva::foundation::error::Result<_> {
        let mut actions = vec!["dispatch_delegated".into()];
        if read {
            actions.push("synthetic_memory_read".into());
        }
        Ok(authority
            .issue_root_grant(Some(m), Some(t), actions, GrantMode::ActAutonomously, None)?
            .grant_id)
    };
    println!(
        "{}",
        json!({"member":reader,"other":other,"task":task,"otherTask":other_task,
        "good":grant(reader.clone(),task.clone(),true)?, "limited":grant(reader.clone(),task.clone(),false)?,
        "otherGrant":grant(other.clone(),task.clone(),true)?,"otherTaskGrant":grant(reader.clone(),other_task.clone(),true)?,
        "revoked":grant(reader.clone(),task.clone(),true)?,"expired":grant(reader.clone(),task.clone(),true)?})
    );
    Ok(())
}
