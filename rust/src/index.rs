use crate::config::SiteConfig;
use anyhow::Result;
use serde_json::Value;

#[cfg(feature = "qdrant")]
use qdrant_client::qdrant::{
    Condition, CreateCollectionBuilder, CreateFieldIndexCollectionBuilder, Distance, FieldType,
    Filter, NamedVectors, PointStruct, QueryPointsBuilder, UpsertPointsBuilder,
    VectorParamsBuilder, VectorsConfigBuilder,
};
#[cfg(feature = "qdrant")]
use qdrant_client::{Payload, Qdrant};

#[derive(Clone, Debug)]
pub struct VectorPoint {
    pub block_id: String,
    pub text: Vec<f32>,
    pub image: Option<Vec<f32>>,
    pub payload: Value,
}

#[cfg(feature = "qdrant")]
pub struct QdrantIndex {
    client: Qdrant,
    collection: String,
    text_dimensions: usize,
    image_dimensions: usize,
}

#[cfg(feature = "qdrant")]
impl QdrantIndex {
    pub fn connect(config: &SiteConfig) -> Result<Self> {
        Ok(Self {
            client: Qdrant::from_url(&config.index.qdrant_url).build()?,
            collection: config.index.collection.clone(),
            text_dimensions: config.index.text_dimensions,
            image_dimensions: config.index.image_dimensions,
        })
    }
    pub async fn healthy(&self) -> bool {
        self.client.health_check().await.is_ok()
    }
    pub async fn ensure(&self) -> Result<()> {
        if !self.client.collection_exists(&self.collection).await? {
            let mut vectors = VectorsConfigBuilder::default();
            vectors.add_named_vector_params(
                "text",
                VectorParamsBuilder::new(self.text_dimensions as u64, Distance::Cosine),
            );
            vectors.add_named_vector_params(
                "image",
                VectorParamsBuilder::new(self.image_dimensions as u64, Distance::Cosine),
            );
            self.client
                .create_collection(
                    CreateCollectionBuilder::new(&self.collection).vectors_config(vectors),
                )
                .await?;
            for field in ["site_id", "tree_id", "page_id", "active"] {
                self.client
                    .create_field_index(
                        CreateFieldIndexCollectionBuilder::new(
                            &self.collection,
                            field,
                            if field == "active" {
                                FieldType::Bool
                            } else {
                                FieldType::Keyword
                            },
                        )
                        .wait(true),
                    )
                    .await?;
            }
        }
        Ok(())
    }
    pub async fn upsert(&self, points: Vec<VectorPoint>) -> Result<()> {
        self.ensure().await?;
        let points = points
            .into_iter()
            .map(|p| {
                let id = uuid::Uuid::new_v5(&uuid::Uuid::NAMESPACE_URL, p.block_id.as_bytes())
                    .to_string();
                let mut vectors = NamedVectors::default().add_vector("text", p.text);
                if let Some(image) = p.image {
                    vectors = vectors.add_vector("image", image)
                };
                Ok(PointStruct::new(id, vectors, Payload::try_from(p.payload)?))
            })
            .collect::<Result<Vec<_>>>()?;
        if !points.is_empty() {
            self.client
                .upsert_points(UpsertPointsBuilder::new(&self.collection, points).wait(true))
                .await?;
        }
        Ok(())
    }
    pub async fn search(
        &self,
        site_id: &str,
        tree_ids: &[String],
        vector: Vec<f32>,
        limit: u64,
    ) -> Result<Vec<Value>> {
        if tree_ids.is_empty() {
            anyhow::bail!("tree routing is mandatory")
        };
        self.ensure().await?;
        let tree_conditions = tree_ids
            .iter()
            .map(|t| Condition::matches("tree_id", t.clone()))
            .collect::<Vec<_>>();
        let filter = Filter::all([
            Condition::matches("site_id", site_id.to_string()),
            Condition::matches("active", true),
            Condition::from(Filter::any(tree_conditions)),
        ]);
        let response = self
            .client
            .query(
                QueryPointsBuilder::new(&self.collection)
                    .using("text")
                    .query(vector)
                    .filter(filter)
                    .limit(limit)
                    .with_payload(true),
            )
            .await?;
        Ok(response.result.into_iter().map(|point|serde_json::json!({"score":point.score,"payload":point.payload.into_iter().map(|(k,v)|(k,v.into_json())).collect::<serde_json::Map<_,_>>() })).collect())
    }
}

#[cfg(not(feature = "qdrant"))]
pub struct QdrantIndex;
#[cfg(not(feature = "qdrant"))]
impl QdrantIndex {
    pub fn connect(_: &SiteConfig) -> Result<Self> {
        anyhow::bail!("Rust core was built without qdrant feature")
    }
    pub async fn healthy(&self) -> bool {
        false
    }
    pub async fn upsert(&self, _: Vec<VectorPoint>) -> Result<()> {
        anyhow::bail!("Rust core was built without qdrant feature")
    }
}
