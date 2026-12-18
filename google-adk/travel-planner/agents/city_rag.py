"""RAG retrieval over the city guide documents in city_docs/.

Loads the per-city markdown files, chunks and embeds them into an in-memory
Chroma vector store at import time, and exposes a LangChain retriever tool
that city_expert.py wraps for use as an ADK tool.
"""

from __future__ import annotations

from pathlib import Path

from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_core.tools import create_retriever_tool
from langchain_openai import OpenAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter


CITY_DOCS_DIR = Path(__file__).resolve().parent / "city_docs"


def _load_city_guide_chunks() -> list[Document]:
    docs = [
        Document(page_content=path.read_text(encoding="utf-8"), metadata={"source": str(path)})
        for path in sorted(CITY_DOCS_DIR.glob("*.md"))
    ]
    splitter = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=80)
    return splitter.split_documents(docs)


_chunks = _load_city_guide_chunks()
_vectorstore = Chroma.from_documents(
    documents=_chunks,
    collection_name="city-guide",
    embedding=OpenAIEmbeddings(),
)
_retriever = _vectorstore.as_retriever(search_kwargs={"k": 4})

city_guide_retriever_tool = create_retriever_tool(
    _retriever,
    "search_city_guide",
    "Search the city guide knowledge base for neighborhoods, activities, "
    "restaurants, and seasonal timing advice. Pass a query naming both the "
    "destination and the topic, e.g. 'San Diego neighborhoods for beaches "
    "and food' or 'New York restaurant recommendations on a low budget'.",
)
