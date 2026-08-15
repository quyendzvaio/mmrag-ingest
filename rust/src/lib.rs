mod config;
mod discovery;
mod domain;
mod engine;
mod http;
mod index;
mod parser;
mod state;
mod storage;
mod worker;

pub use config::SiteConfig;
pub use engine::CoreEngine;

pub async fn command(
    config: &str,
    name: &str,
    argument: Option<&str>,
    pull_models: bool,
) -> anyhow::Result<serde_json::Value> {
    let engine = CoreEngine::from_config(config)?;
    match name {
        "discover" => engine.discover().await,
        "sync" => engine.sync().await,
        "status" => engine.status(),
        "validate" => engine.validate(pull_models).await,
        "export-tree" => {
            engine
                .export_tree(argument.ok_or_else(|| anyhow::anyhow!("tree_id is required"))?)
                .await
        }
        _ => anyhow::bail!("unknown native command: {name}"),
    }
}

pub async fn search(
    config: &str,
    query: &str,
    tree_ids: &[String],
    limit: u64,
) -> anyhow::Result<serde_json::Value> {
    CoreEngine::from_config(config)?
        .search(query, tree_ids, limit)
        .await
}

#[cfg(feature = "python")]
fn runtime() -> pyo3::PyResult<tokio::runtime::Runtime> {
    tokio::runtime::Runtime::new()
        .map_err(|error| pyo3::exceptions::PyRuntimeError::new_err(error.to_string()))
}

#[cfg(feature = "python")]
fn python_error(error: anyhow::Error) -> pyo3::PyErr {
    pyo3::exceptions::PyRuntimeError::new_err(format!("{error:#}"))
}

#[cfg(feature = "python")]
#[pyo3::pyfunction(signature = (config_path, command_name, argument=None, pull_models=false))]
fn native_command(
    config_path: &str,
    command_name: &str,
    argument: Option<&str>,
    pull_models: bool,
) -> pyo3::PyResult<String> {
    let value = runtime()?
        .block_on(command(config_path, command_name, argument, pull_models))
        .map_err(python_error)?;
    serde_json::to_string(&value)
        .map_err(|error| pyo3::exceptions::PyRuntimeError::new_err(error.to_string()))
}

#[cfg(feature = "python")]
#[pyo3::pyfunction(signature = (config_path, query, tree_ids, limit=10))]
fn native_search(
    config_path: &str,
    query: &str,
    tree_ids: Vec<String>,
    limit: u64,
) -> pyo3::PyResult<String> {
    let value = runtime()?
        .block_on(search(config_path, query, &tree_ids, limit))
        .map_err(python_error)?;
    serde_json::to_string(&value)
        .map_err(|error| pyo3::exceptions::PyRuntimeError::new_err(error.to_string()))
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
fn canonicalize(url: &str) -> pyo3::PyResult<String> {
    domain::canonicalize_url(url)
        .map_err(|error| pyo3::exceptions::PyValueError::new_err(error.to_string()))
}

#[cfg(feature = "python")]
#[pyo3::pymodule]
fn _native(module: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    use pyo3::types::PyModuleMethods;
    module.add_function(pyo3::wrap_pyfunction!(native_command, module)?)?;
    module.add_function(pyo3::wrap_pyfunction!(native_search, module)?)?;
    module.add_function(pyo3::wrap_pyfunction!(canonicalize, module)?)?;
    module.add("CORE_VERSION", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_removes_tracking() {
        assert_eq!(
            domain::canonicalize_url("https://example.test/a/?utm_source=x&b=2#x").unwrap(),
            "https://example.test/a?b=2"
        );
    }
}
