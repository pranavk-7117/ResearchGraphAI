"""
Academic Paper Discovery Service for ResearchGraphAI.

Fetches literature candidates across OpenAlex, Semantic Scholar, and arXiv.
Performs robust multi-stage deduplication, vector-based semantic ranking,
and records candidates in the database without auto-processing.
"""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import math
import os
import re
from typing import Any
from rapidfuzz import fuzz
from sqlalchemy.orm import Session

from app.clients import ArxivClient, OpenAlexClient, RawCandidatePaper, SemanticScholarClient
from app import models
from app.dsa.hashtable import HashTable
from app.dsa.heap import top_k
from app.services.embeddings import EmbeddingService, cosine_similarity
from app.services.llm import LLMService


def normalize_title(title: str) -> str:
    """Normalize title for hashing and fuzzy comparison."""
    clean = re.sub(r"[^\w\s]", "", title.lower())
    return " ".join(clean.split())


def hash_title(title: str) -> str:
    return hashlib.sha256(normalize_title(title).encode("utf-8")).hexdigest()


class DiscoveryService:
    def __init__(self):
        self.openalex = OpenAlexClient()
        self.semantic_scholar = SemanticScholarClient()
        self.arxiv = ArxivClient()
        self.embeddings = EmbeddingService()
        self.llm = LLMService()

    def expand_topic_queries(self, topic: str) -> list[str]:
        """
        Use LLM to expand a broad topic into focused academic search queries.
        If LLM is unconfigured, returns [topic] without synthetic fixed templates.
        """
        if not self.llm.is_available():
            return [topic]

        prompt = (
            f"You are a research librarian. Given the user's research topic '{topic}', "
            "generate 2 to 3 distinct concise academic keyword search queries (3 to 6 words each) "
            "to retrieve relevant literature from scholarly databases. "
            "Do NOT include boolean operators like AND/OR, quotes, or date ranges. "
            "Output strictly one search query per line with no numbers, bullets, or commentary."
        )
        try:
            res = self.llm.complete(prompt)
            queries = [q.strip().replace('"', "") for q in res.splitlines() if q.strip()]
            valid = [q for q in queries if len(q) > 3][:3]
            if topic not in valid:
                valid.insert(0, topic)
            return valid[:3]
        except Exception:
            return [topic]

    def discover_candidates(
        self,
        db: Session,
        project_id: int,
        topic: str,
        limit: int = 25,
        year_min: int | None = None,
        year_max: int | None = None,
        oa_only: bool = False,
        ranking_mode: str = "balanced",
        progress_callback: Any = None,
    ) -> list[models.ProjectPaper]:
        """
        Main discovery entry point: searches sources, deduplicates, ranks candidates,
        and saves candidate records in project_papers.
        """
        if progress_callback:
            progress_callback(0.25, "expanding_search_queries")
        queries = self.expand_topic_queries(topic)

        # Update project filters and expanded queries
        project = db.query(models.ResearchProject).filter(models.ResearchProject.id == project_id).first()
        if project:
            current_filters = project.filters or {}
            current_filters.update({
                "expanded_queries": queries,
                "ranking_mode": ranking_mode,
                "year_min": year_min,
                "year_max": year_max,
                "oa_only": oa_only,
            })
            project.filters = current_filters
            db.commit()

        if progress_callback:
            progress_callback(0.40, "querying_academic_databases")

        raw_candidates: list[RawCandidatePaper] = []
        per_query_limit = max(10, limit // len(queries) + 5)

        # Fast parallel candidate retrieval across sources (I/O bound, 9 concurrent threads)
        tasks = []
        with ThreadPoolExecutor(max_workers=min(9, len(queries) * 3)) as executor:
            for q in queries:
                tasks.append(executor.submit(self.openalex.search, q, limit=per_query_limit, year_min=year_min, year_max=year_max, oa_only=oa_only))
                tasks.append(executor.submit(self.semantic_scholar.search, q, limit=per_query_limit, year_min=year_min, year_max=year_max, oa_only=oa_only))
                tasks.append(executor.submit(self.arxiv.search, q, limit=per_query_limit, year_min=year_min, year_max=year_max, oa_only=oa_only))

            for future in as_completed(tasks):
                try:
                    res = future.result()
                    if res:
                        raw_candidates.extend(res)
                except Exception:
                    continue

        # 1. Deduplicate
        if progress_callback:
            progress_callback(0.65, "deduplicating_candidates")
        deduped = self._deduplicate_candidates(raw_candidates)

        # 2. Embed and Rank
        if progress_callback:
            progress_callback(0.80, "ranking_by_semantic_relevance")
        ranked = self._rank_candidates(deduped, topic=topic, mode=ranking_mode, limit=limit)

        # 3. Upsert global papers and project_papers
        if progress_callback:
            progress_callback(0.95, "saving_candidates")
        results = self._persist_candidates(db, project_id, ranked)
        return results

    def _deduplicate_candidates(self, candidates: list[RawCandidatePaper]) -> list[RawCandidatePaper]:
        seen_dois: dict[str, RawCandidatePaper] = {}
        seen_s2: dict[str, RawCandidatePaper] = {}
        seen_arxiv: dict[str, RawCandidatePaper] = {}
        seen_hashes = HashTable()
        unique: list[RawCandidatePaper] = []

        def _merge_sources(target: RawCandidatePaper, incoming: RawCandidatePaper) -> None:
            combined = set(target.sources or ([target.source] if target.source else []))
            combined.update(incoming.sources or ([incoming.source] if incoming.source else []))
            target.sources = sorted(combined)

        for c in candidates:
            # Check DOI
            if c.doi:
                doi_norm = c.doi.strip().lower()
                if doi_norm in seen_dois:
                    _merge_sources(seen_dois[doi_norm], c)
                    continue

            # Check S2
            if c.source == "semantic_scholar" and c.external_id and c.external_id in seen_s2:
                _merge_sources(seen_s2[c.external_id], c)
                continue

            # Check arXiv
            if c.source == "arxiv" and c.external_id and c.external_id in seen_arxiv:
                _merge_sources(seen_arxiv[c.external_id], c)
                continue

            # Check normalized title hash
            thash = hash_title(c.title)
            existing_hash_match = seen_hashes.get(thash)
            if existing_hash_match is not None:
                _merge_sources(existing_hash_match, c)
                continue

            # Fuzzy match check against recent unique items
            fuzzy_target: RawCandidatePaper | None = None
            norm_curr = normalize_title(c.title)
            for u in unique[-50:]:
                norm_u = normalize_title(u.title)
                if fuzz.token_set_ratio(norm_curr, norm_u) > 88:
                    fuzzy_target = u
                    break

            if fuzzy_target is not None:
                _merge_sources(fuzzy_target, c)
                continue

            c.sources = sorted(set(c.sources or ([c.source] if c.source else [])))
            if c.doi:
                seen_dois[c.doi.strip().lower()] = c
            if c.source == "semantic_scholar" and c.external_id:
                seen_s2[c.external_id] = c
            if c.source == "arxiv" and c.external_id:
                seen_arxiv[c.external_id] = c
            seen_hashes.put(thash, c)
            unique.append(c)

        return unique

    def _rank_candidates(
        self,
        candidates: list[RawCandidatePaper],
        topic: str,
        mode: str = "balanced",
        limit: int = 25,
    ) -> list[tuple[RawCandidatePaper, float, dict[str, Any]]]:
        if not candidates:
            return []

        # Embed topic
        topic_vector = self.embeddings.embed(topic)

        # Batch embed candidate title + abstract
        texts_to_embed = [
            f"{c.title}. {c.abstract or ''}".strip()
            for c in candidates
        ]
        doc_vectors = self.embeddings.embed_batch(texts_to_embed)

        current_year = datetime.now(timezone.utc).year

        # Configurable ranking weights
        if mode == "recent":
            w_rel, w_rec, w_cit, w_oa = 0.35, 0.45, 0.10, 0.10
        elif mode == "citations":
            w_rel, w_rec, w_cit, w_oa = 0.35, 0.10, 0.45, 0.10
        elif mode == "relevant":
            w_rel, w_rec, w_cit, w_oa = 0.70, 0.10, 0.10, 0.10
        else:  # balanced
            w_rel, w_rec, w_cit, w_oa = 0.50, 0.20, 0.15, 0.15

        scored: list[tuple[RawCandidatePaper, float, dict[str, Any]]] = []

        for candidate, vector in zip(candidates, doc_vectors):
            # 1. Semantic similarity
            sim = max(0.0, cosine_similarity(topic_vector, vector))

            # 2. Recency score (decay over 25 years)
            if candidate.year and candidate.year > 1900:
                recency = max(0.0, 1.0 - (current_year - candidate.year) / 25.0)
            else:
                recency = 0.3

            # 3. Citation influence (log-scaled)
            cit_score = min(1.0, math.log1p(candidate.citation_count) / math.log1p(500))

            # 4. Open-access availability
            oa_score = 1.0 if candidate.oa_pdf_url else 0.2

            total_score = (
                sim * w_rel +
                recency * w_rec +
                cit_score * w_cit +
                oa_score * w_oa
            )

            score_components = {
                "total_score": round(total_score, 4),
                "semantic_relevance": round(sim, 4),
                "recency_score": round(recency, 4),
                "citation_influence": round(cit_score, 4),
                "open_access_score": round(oa_score, 4),
                "ranking_mode": mode,
                "weights": {
                    "relevance": w_rel,
                    "recency": w_rec,
                    "citations": w_cit,
                    "open_access": w_oa,
                },
            }

            scored.append((candidate, total_score, score_components))

        # Select top `limit` descending using O(N log K) hand-built MinHeap top_k
        return top_k(scored, limit, key=lambda x: x[1], reverse=True)

    def _persist_candidates(
        self,
        db: Session,
        project_id: int,
        ranked: list[tuple[RawCandidatePaper, float, dict[str, Any]]],
    ) -> list[models.ProjectPaper]:
        if not ranked:
            return []

        persisted_entries: list[models.ProjectPaper] = []

        # 1. Batch-fetch existing papers by DOI and title_hash to avoid N+1 remote round-trips
        dois = [cand.doi.strip() for cand, _, _ in ranked if cand.doi]
        thashes = [hash_title(cand.title) for cand, _, _ in ranked]

        existing_by_doi: dict[str, models.Paper] = {}
        if dois:
            for p in db.query(models.Paper).filter(models.Paper.doi.in_(dois)).all():
                if p.doi:
                    existing_by_doi[p.doi.lower()] = p

        existing_by_hash: dict[str, models.Paper] = {}
        if thashes:
            for p in db.query(models.Paper).filter(models.Paper.title_hash.in_(thashes)).all():
                if p.title_hash:
                    existing_by_hash[p.title_hash] = p

        # 2. Resolve or insert Papers
        paper_map: list[tuple[RawCandidatePaper, models.Paper, float, dict[str, Any], int]] = []
        for rank_idx, (cand, score, components) in enumerate(ranked, start=1):
            thash = hash_title(cand.title)
            paper = None
            if cand.doi and cand.doi.lower() in existing_by_doi:
                paper = existing_by_doi[cand.doi.lower()]
            elif thash in existing_by_hash:
                paper = existing_by_hash[thash]

            if not paper:
                paper = models.Paper(
                    doi=cand.doi,
                    openalex_id=cand.external_id if cand.source == "openalex" else None,
                    s2_id=cand.external_id if cand.source == "semantic_scholar" else None,
                    arxiv_id=cand.external_id if cand.source == "arxiv" else None,
                    title_hash=thash,
                    title=cand.title,
                    abstract=cand.abstract,
                    authors=cand.authors,
                    year=cand.year,
                    date=cand.date,
                    venue=cand.venue,
                    url=cand.url,
                    oa_status=cand.oa_status,
                    oa_pdf_url=cand.oa_pdf_url,
                    license=cand.license,
                    citation_count=cand.citation_count,
                    source_name=cand.source,
                    external_id=cand.external_id,
                    original_url=cand.url,
                )
                db.add(paper)
                db.flush()
                if cand.doi:
                    existing_by_doi[cand.doi.lower()] = paper
                existing_by_hash[thash] = paper

            paper_map.append((cand, paper, score, components, rank_idx))

        # 3. Batch-fetch existing ProjectPaper records in 1 query
        paper_ids = [p.id for _, p, _, _, _ in paper_map]
        existing_pps: dict[int, models.ProjectPaper] = {
            pp.paper_id: pp
            for pp in db.query(models.ProjectPaper)
            .filter(
                models.ProjectPaper.project_id == project_id,
                models.ProjectPaper.paper_id.in_(paper_ids),
            )
            .all()
        }

        # 4. Upsert ProjectPaper records
        for cand, paper, score, components, rank_idx in paper_map:
            cand_sources = sorted(set(cand.sources or ([cand.source] if cand.source else [])))
            project_paper = existing_pps.get(paper.id)

            if not project_paper:
                project_paper = models.ProjectPaper(
                    project_id=project_id,
                    paper_id=paper.id,
                    rank=rank_idx,
                    relevance_score=score,
                    score_components=components,
                    selected=False,  # Discovery strictly produces candidates
                    processing_status="discovered",
                    abstract_only=cand.metadata_only,
                    sources=cand_sources,
                )
                db.add(project_paper)
            else:
                project_paper.rank = rank_idx
                project_paper.relevance_score = score
                project_paper.score_components = components
                project_paper.sources = sorted(set(project_paper.sources or []) | set(cand_sources))

            persisted_entries.append(project_paper)

        # 5. Batch-fetch and insert raw references without N*M sequential queries
        existing_refs: set[tuple[int, str]] = set(
            db.query(models.PaperReference.citing_paper_id, models.PaperReference.raw_reference)
            .filter(models.PaperReference.citing_paper_id.in_(paper_ids))
            .all()
        )

        for cand, paper, _, _, _ in paper_map:
            for ref in cand.raw_references[:20]:
                ref_str = str(ref)
                if (paper.id, ref_str) not in existing_refs:
                    db.add(
                        models.PaperReference(
                            citing_paper_id=paper.id,
                            raw_reference=ref_str,
                            source="api",
                            resolved=False,
                        )
                    )
                    existing_refs.add((paper.id, ref_str))

        db.commit()
        return persisted_entries
