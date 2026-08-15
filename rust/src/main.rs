use clap::{Parser, Subcommand};

#[derive(Parser)]
#[command(
    name = "mmrag-ingest",
    version,
    about = "Rust control plane for multimodal RAG ingestion"
)]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}
#[derive(Subcommand)]
enum Commands {
    Discover {
        #[arg(long)]
        site: Option<String>,
        #[arg(long)]
        config: Option<String>,
    },
    Sync {
        #[arg(long)]
        site: Option<String>,
        #[arg(long)]
        config: Option<String>,
    },
    Status {
        #[arg(long)]
        site: Option<String>,
        #[arg(long)]
        config: Option<String>,
    },
    Validate {
        #[arg(long)]
        site: Option<String>,
        #[arg(long)]
        config: Option<String>,
        #[arg(long)]
        pull_models: bool,
    },
    ExportTree {
        #[arg(long)]
        site: Option<String>,
        #[arg(long)]
        config: Option<String>,
        #[arg(long)]
        tree: String,
    },
    Search {
        #[arg(long)]
        site: Option<String>,
        #[arg(long)]
        config: Option<String>,
        #[arg(long)]
        query: String,
        #[arg(long = "tree", required = true)]
        trees: Vec<String>,
        #[arg(long, default_value_t = 10)]
        limit: u64,
    },
}
fn config_path(site: Option<String>, config: Option<String>) -> anyhow::Result<String> {
    config
        .or_else(|| site.map(|s| format!("sites/{s}.yaml")))
        .ok_or_else(|| anyhow::anyhow!("provide --site or --config"))
}
#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    let value = match cli.command {
        Commands::Discover { site, config } => {
            _native::command(&config_path(site, config)?, "discover", None, false).await?
        }
        Commands::Sync { site, config } => {
            _native::command(&config_path(site, config)?, "sync", None, false).await?
        }
        Commands::Status { site, config } => {
            _native::command(&config_path(site, config)?, "status", None, false).await?
        }
        Commands::Validate {
            site,
            config,
            pull_models,
        } => _native::command(&config_path(site, config)?, "validate", None, pull_models).await?,
        Commands::ExportTree { site, config, tree } => {
            _native::command(
                &config_path(site, config)?,
                "export-tree",
                Some(&tree),
                false,
            )
            .await?
        }
        Commands::Search {
            site,
            config,
            query,
            trees,
            limit,
        } => _native::search(&config_path(site, config)?, &query, &trees, limit).await?,
    };
    println!("{}", serde_json::to_string_pretty(&value)?);
    Ok(())
}
