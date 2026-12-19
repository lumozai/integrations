"""RAG over the city guides in city_docs/: LangChain's InMemoryVectorStore with Amazon Titan embeddings.

The index is built on first search (about a dozen embedding calls) and kept for the life of the
process. The search goes through a LangChain retriever, so OpenInference records a retriever span
with the documents it returned.
"""

from __future__ import annotations

import threading
from pathlib import Path

from langchain_aws import BedrockEmbeddings
from langchain_core.documents import Document
from langchain_core.tools import tool
from langchain_core.vectorstores import InMemoryVectorStore, VectorStoreRetriever
from langchain_text_splitters import RecursiveCharacterTextSplitter

from .config import EMBED_MODEL_ID, REGION

CITY_DOCS_DIR = Path(__file__).resolve().parent / "city_docs"
TOP_K = 4

_retriever: VectorStoreRetriever | None = None
_lock = threading.Lock()


def _build_retriever() -> VectorStoreRetriever:
    docs = [
        Document(page_content=path.read_text(encoding="utf-8"), metadata={"source": path.name})
        for path in sorted(CITY_DOCS_DIR.glob("*.md"))
    ]
    chunks = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=80).split_documents(docs)
    store = InMemoryVectorStore.from_documents(
        chunks, BedrockEmbeddings(model_id=EMBED_MODEL_ID, region_name=REGION)
    )
    return store.as_retriever(search_kwargs={"k": TOP_K})


def get_retriever() -> VectorStoreRetriever:
    global _retriever
    if _retriever is None:
        with _lock:
            if _retriever is None:
                _retriever = _build_retriever()
    return _retriever


@tool
def search_city_guide(query: str) -> str:
    """Search the city guide knowledge base for neighborhoods, activities, restaurants, and seasonal timing advice.

    Pass a query naming both the destination and the topic, e.g. "San Diego neighborhoods for beaches
    and food" or "New York restaurants on a low budget".
    """
    docs = get_retriever().invoke(query)
    if not docs:
        return "No city guide passages found."
    return "\n\n---\n\n".join(f"[{d.metadata.get('source')}]\n{d.page_content}" for d in docs)
