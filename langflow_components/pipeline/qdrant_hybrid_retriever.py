"""Гибридный ретривер ГОСТ-чата (dense + BM25 + RRF).

До этого файла компонент жил только внутри flow: его код лежал в
``flow.data`` и в git не попадал. Из-за этого правку нельзя ни проверить,
ни откатить — а нужна она была срочно: кубик брал вектор запроса у
``EmbeddingModelComponent``, то есть у langchain-овского
``OpenAIEmbeddings``, который при ``check_embedding_ctx_length=True``
отправляет в ``/v1/embeddings`` **id токенов** tiktoken вместо текста.
vLLM декодирует их своим токенизатором, и вектор запроса перестаёт
соответствовать векторам документов (косинус 0.36 с честным эмбеддингом).

Поэтому здесь тот же приём, что в ``EoszRetriever``: при заданном
``embed_base_url`` вектор считается прямым HTTP-запросом.

Синхронизация в flow — как у остальных компонентов::

    python langflow_components/tools/sync_flows.py \
        --component QdrantHybridRetriever --apply
"""

from __future__ import annotations

import json

from lfx.custom.custom_component.component import Component
from lfx.io import HandleInput, IntInput, MessageInput, Output, StrInput
from langflow.schema import Data
from qdrant_client import QdrantClient, models


class QdrantHybridRetriever(Component):
    display_name = "Qdrant Hybrid Retriever (Dense + BM25 + RRF)"
    description = (
        "Гибридный поиск: dense-эмбеддинг + sparse BM25, слияние через RRF "
        "на стороне Qdrant"
    )
    icon = "search"

    _sparse_encoder = None

    inputs = [
        MessageInput(name="query", display_name="Query"),
        HandleInput(
            name="embedding_model",
            display_name="Embedding Model",
            input_types=["Embeddings"],
            info="Подключите выход Embeddings компонента EmbeddingModelComponent",
        ),
        StrInput(name="qdrant_url", display_name="Qdrant URL", value="http://qdrant:6333"),
        StrInput(name="collection_name", display_name="Collection", value="gost_chunks"),
        StrInput(name="dense_vector_name", display_name="Dense vector name", value="text-dense"),
        StrInput(name="sparse_vector_name", display_name="Sparse vector name", value="text-sparse"),
        IntInput(name="top_k", display_name="Top K", value=8),
        IntInput(name="prefetch_limit", display_name="Prefetch limit", value=30),
        StrInput(
            name="embed_base_url",
            display_name="Embedding base URL",
            value="http://embedding-ru:8080/v1",
            info=(
                "Адрес OpenAI-совместимого /v1/embeddings. Если задан, вектор "
                "запроса считается прямым HTTP-запросом, а подключённая модель "
                "не используется: langchain отправляет в API токены tiktoken "
                "вместо текста. Пусто — считать через подключённую модель. "
                "Адрес обязан совпадать с тем, которым собран индекс."
            ),
        ),
        StrInput(
            name="embed_model",
            display_name="Embedding model name",
            value="deepvk/USER-bge-m3",
            info=(
                "Имя модели для прямого HTTP-запроса к /v1/embeddings. Должно "
                "быть тем, что реально обслуживает embed_base_url, и тем же, "
                "чем считались векторы документов."
            ),
        ),
    ]

    outputs = [
        Output(name="documents", display_name="Retrieved Chunks", method="retrieve"),
    ]

    @classmethod
    def _get_sparse_encoder(cls):
        """BM25-энкодер кэшируем на классе — инициализация ~1 сек."""
        if cls._sparse_encoder is None:
            from fastembed import SparseTextEmbedding

            cls._sparse_encoder = SparseTextEmbedding(model_name="Qdrant/bm25")
        return cls._sparse_encoder

    def _embeddings_url(self) -> str:
        """Полный адрес /v1/embeddings из ``embed_base_url`` (пусто — не задан)."""
        base = (getattr(self, "embed_base_url", "") or "").strip().rstrip("/")
        if not base:
            return ""
        if not base.endswith("/v1"):
            base += "/v1"
        return base + "/embeddings"

    def _http_embeddings(self, texts: list[str]) -> list[list[float]]:
        """Прямой вызов /v1/embeddings: в модель уходит текст, а не токены."""
        import urllib.request

        url = self._embeddings_url()
        model = (getattr(self, "embed_model", "") or "").strip()
        body = json.dumps({"model": model, "input": list(texts)}).encode()
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=600) as response:
            payload = json.load(response)
        return [item["embedding"] for item in payload["data"]]

    def _embed_query(self, text: str) -> list[float]:
        if self._embeddings_url():
            return self._http_embeddings([text])[0]
        return self.embedding_model.embed_query(text)

    def retrieve(self) -> list[Data]:
        query_text = self.query.text if hasattr(self.query, "text") else str(self.query)

        # 1. Dense — прямым HTTP-запросом (см. docstring модуля)
        dense_vec = self._embed_query(query_text)

        # 2. Sparse BM25 — локально, тот же энкодер, что и при ингесте
        sparse_emb = list(self._get_sparse_encoder().embed([query_text]))[0]
        sparse_vec = models.SparseVector(
            indices=sparse_emb.indices.tolist(),
            values=sparse_emb.values.tolist(),
        )

        # 3. Гибридный запрос с RRF
        client = QdrantClient(url=self.qdrant_url)
        response = client.query_points(
            collection_name=self.collection_name,
            prefetch=[
                models.Prefetch(
                    query=dense_vec,
                    using=self.dense_vector_name,
                    limit=self.prefetch_limit,
                ),
                models.Prefetch(
                    query=sparse_vec,
                    using=self.sparse_vector_name,
                    limit=self.prefetch_limit,
                ),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=self.top_k,
            with_payload=True,
        )

        # 4. Нативный для Langflow возврат
        results: list[Data] = []
        for point in response.points:
            payload = point.payload or {}
            results.append(Data(
                text=payload.get("text", ""),
                data={
                    "score": point.score,
                    "chunk_index": payload.get("chunk_index"),
                    "block_type": payload.get("block_type"),
                    "section": payload.get("section"),
                    "table_id": payload.get("table_id"),
                    "table_caption": payload.get("table_caption"),
                    "part": payload.get("part"),
                    "filename": payload.get("filename"),
                },
            ))
        return results
        dense_vec = self._embed_query(query_text)