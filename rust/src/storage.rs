use anyhow::{Context, Result};
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};

#[derive(Clone)]
pub struct ArtifactStore {
    root: PathBuf,
}

impl ArtifactStore {
    pub fn new(root: impl Into<PathBuf>) -> Result<Self> {
        let root = root.into();
        for name in ["objects", "pages", "trees", "runs", "exports"] {
            std::fs::create_dir_all(root.join(name))?;
        }
        Ok(Self { root })
    }
    pub fn put_object(&self, data: &[u8], extension: &str) -> Result<(String, PathBuf)> {
        let digest = hex::encode(Sha256::digest(data));
        let suffix = if extension.starts_with('.') {
            extension.into()
        } else {
            format!(".{extension}")
        };
        let dir = self.root.join("objects").join(&digest[..2]);
        std::fs::create_dir_all(&dir)?;
        let path = dir.join(format!("{digest}{suffix}"));
        if !path.exists() {
            std::fs::write(&path, data)?;
        }
        Ok((digest, path))
    }
    pub fn write_page<T: Serialize>(
        &self,
        page_id: &str,
        version: &str,
        html: &str,
        markdown: &str,
        manifest: &T,
    ) -> Result<PathBuf> {
        let dir = self.root.join("pages").join(page_id).join(version);
        std::fs::create_dir_all(&dir)?;
        atomic_write(&dir.join("raw.html"), html.as_bytes())?;
        atomic_write(&dir.join("clean.md"), markdown.as_bytes())?;
        atomic_write(
            &dir.join("manifest.json"),
            serde_json::to_vec_pretty(manifest)?.as_slice(),
        )?;
        Ok(dir)
    }
    pub fn write_run<T: Serialize>(&self, run_id: &str, report: &T) -> Result<PathBuf> {
        let path = self.root.join("runs").join(format!("{run_id}.json"));
        atomic_write(&path, &serde_json::to_vec_pretty(report)?)?;
        Ok(path)
    }
    pub fn write_tree<T: Serialize>(&self, tree_id: &str, manifest: &T) -> Result<PathBuf> {
        let dir = self.root.join("trees").join(tree_id);
        std::fs::create_dir_all(&dir)?;
        let path = dir.join("manifest.json");
        atomic_write(&path, &serde_json::to_vec_pretty(manifest)?)?;
        Ok(path)
    }
}

fn atomic_write(path: &Path, bytes: &[u8]) -> Result<()> {
    let parent = path.parent().context("path has no parent")?;
    std::fs::create_dir_all(parent)?;
    let temp = parent.join(format!(
        ".{}.{}.tmp",
        path.file_name().unwrap().to_string_lossy(),
        uuid::Uuid::new_v4()
    ));
    std::fs::write(&temp, bytes)?;
    std::fs::rename(temp, path)?;
    Ok(())
}
