use crate::{
    config::SiteConfig,
    state::{Job, StateStore},
};
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    path::{Path, PathBuf},
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixStream,
    process::{Child, Command},
    time::sleep,
};

pub const PROTOCOL_VERSION: u16 = 1;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct WorkerRequest {
    pub protocol_version: u16,
    pub job_id: String,
    pub operation: String,
    pub input_hash: String,
    pub artifact_path: String,
    pub processor_id: String,
    pub model_version: String,
    pub prompt_version: String,
    pub options: Value,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct WorkerResponse {
    pub protocol_version: u16,
    pub job_id: String,
    pub ok: bool,
    #[serde(default)]
    pub result: Value,
    #[serde(default)]
    pub error_code: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
}

impl WorkerRequest {
    pub fn new(
        operation: impl Into<String>,
        input_hash: impl Into<String>,
        artifact_path: &Path,
        processor_id: impl Into<String>,
        model_version: impl Into<String>,
        prompt_version: impl Into<String>,
        options: Value,
    ) -> Self {
        let operation = operation.into();
        let input_hash = input_hash.into();
        let processor_id = processor_id.into();
        let model_version = model_version.into();
        let prompt_version = prompt_version.into();
        let identity =
            format!("{operation}:{input_hash}:{processor_id}:{model_version}:{prompt_version}");
        Self {
            protocol_version: PROTOCOL_VERSION,
            job_id: uuid::Uuid::new_v5(&uuid::Uuid::NAMESPACE_URL, identity.as_bytes()).to_string(),
            operation,
            input_hash,
            artifact_path: artifact_path.display().to_string(),
            processor_id,
            model_version,
            prompt_version,
            options,
        }
    }
    pub fn as_job(&self) -> Job {
        Job {
            job_id: self.job_id.clone(),
            operation: self.operation.clone(),
            input_hash: self.input_hash.clone(),
            artifact_path: self.artifact_path.clone(),
            processor_id: self.processor_id.clone(),
            model_version: self.model_version.clone(),
            prompt_version: self.prompt_version.clone(),
            options: self.options.clone(),
            status: "pending".into(),
            attempts: 0,
        }
    }
}

pub struct WorkerClient {
    config: SiteConfig,
    state: StateStore,
    kind: String,
    socket: PathBuf,
    child: Option<Child>,
}

impl WorkerClient {
    pub fn new(config: &SiteConfig, state: StateStore, kind: &str) -> Self {
        let socket = if kind == "browser" {
            config.browser_socket()
        } else {
            config.ml_socket()
        };
        Self {
            config: config.clone(),
            state,
            kind: kind.into(),
            socket,
            child: None,
        }
    }
    async fn ensure(&mut self) -> Result<()> {
        if UnixStream::connect(&self.socket).await.is_ok() {
            return Ok(());
        }
        let autostart = std::env::var("MMRAG_WORKERS_AUTOSTART")
            .map(|value| value != "0")
            .unwrap_or(self.config.workers.autostart);
        if !autostart {
            anyhow::bail!(
                "{} worker unavailable at {}",
                self.kind,
                self.socket.display()
            )
        }
        std::fs::create_dir_all(&self.config.workers.socket_dir)?;
        let _ = std::fs::remove_file(&self.socket);
        let mut cmd = Command::new(&self.config.workers.python);
        cmd.arg("-m")
            .arg("mmrag_ingest.workers")
            .arg(&self.kind)
            .arg("--socket")
            .arg(&self.socket)
            .arg("--cas-root")
            .arg(self.config.site_dir().join("objects"))
            .arg("--output-root")
            .arg(self.config.site_dir().join("worker-output"))
            .arg("--config")
            .arg(&self.config.config_path);
        cmd.kill_on_drop(true);
        self.child = Some(cmd.spawn().context("failed to start Python worker")?);
        for _ in 0..80 {
            if UnixStream::connect(&self.socket).await.is_ok() {
                return Ok(());
            }
            sleep(Duration::from_millis(100)).await;
        }
        anyhow::bail!(
            "{} worker did not create socket {}",
            self.kind,
            self.socket.display()
        )
    }
    pub async fn call(&mut self, request: WorkerRequest) -> Result<Value> {
        if let Some(cached) = self.state.cached_job_result(&request.job_id)? {
            return Ok(cached);
        }
        self.state.enqueue(&request.as_job())?;
        self.ensure().await?;
        self.state.mark_job_leased(&request.job_id)?;
        let mut stream = UnixStream::connect(&self.socket).await?;
        let payload = rmp_serde::to_vec_named(&request)?;
        stream.write_u32(payload.len() as u32).await?;
        stream.write_all(&payload).await?;
        let size = stream.read_u32().await? as usize;
        if size > 32 * 1024 * 1024 {
            anyhow::bail!("worker response exceeds 32 MiB")
        };
        let mut body = vec![0; size];
        stream.read_exact(&mut body).await?;
        let response: WorkerResponse = rmp_serde::from_slice(&body)?;
        if response.protocol_version != PROTOCOL_VERSION || response.job_id != request.job_id {
            self.state
                .finish_job(&request.job_id, None, Some("protocol_mismatch"))?;
            anyhow::bail!("worker protocol mismatch")
        }
        if !response.ok {
            let code = response.error_code.as_deref().unwrap_or("worker_error");
            self.state.finish_job(&request.job_id, None, Some(code))?;
            anyhow::bail!("{}: {}", code, response.error.unwrap_or_default())
        }
        self.state
            .finish_job(&request.job_id, Some(&response.result), None)?;
        Ok(response.result)
    }
}
