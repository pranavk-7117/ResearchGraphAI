"""
REST API Routes for ResearchGraphAI.

Structured around:
- User-owned research projects
- Academic literature candidate discovery (separate from processing)
- Candidate selection and resilient background processing
- Evidence-grounded graph, clusters, evolution, gaps, and literature reviews
- Passage-attributed RAG chat
- Uploaded manuscript comparison
- Job queue status tracking
"""

import threading
from typing import Annotated
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import AuthenticatedUser, get_current_user, verify_project_ownership
from app.database import get_db
from app.dm.partial_order import transitive_closure, transitive_reduction
from app.dm.reading_path import compute_reading_path
from app.dsa.graph import Graph as DSAGraph, has_cycle
from app.dsa.trie import Trie
from app.services.constants import (
    RELATION_CITES,
    RELATION_COUPLING,
    RELATION_SIMILAR,
    layer_for_relation,
)
from app.services.chat import ChatService
from app.services.clustering import ClusteringService
from app.services.compare import CompareService
from app.services.completeness import CompletenessService
from app.services.dbms_queries import (
    get_citation_ancestors_recursive,
    get_cluster_representatives_window,
    get_project_stats_from_view,
    list_user_project_stats,
    refresh_field_growth_mv,
)
from app.services.discovery import DiscoveryService
from app.services.embeddings import EmbeddingService
from app.services.evolution import EvolutionService
from app.services.facts_extraction import FactExtractionService
from app.services.gap_matrix import build_method_task_matrix
from app.services.gaps import GapsService
from app.services.jobs import JobService
from app.services.literature_review import LiteratureReviewService
from app.services.pdf_processing import PDFProcessingService
from app.services.relations import RelationsService
from app.storage import storage_service

router = APIRouter()


# ==============================================================================
# Research Projects
# ==============================================================================

@router.post("/projects", response_model=schemas.ProjectOut, status_code=status.HTTP_201_CREATED)
def create_project(
    data: schemas.ProjectCreate,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new research project workspace."""
    project = models.ResearchProject(
        user_id=user.id,
        topic=data.topic.strip(),
        filters=data.filters,
        status="active",
        corpus_version=1,
    )
    db.add(project)
    db.commit()
    db.refresh(project)

    return schemas.ProjectOut(
        id=project.id,
        user_id=project.user_id,
        topic=project.topic,
        status=project.status,
        filters=project.filters or {},
        corpus_version=project.corpus_version,
        paper_count=0,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


@router.get("/projects", response_model=list[schemas.ProjectOut])
def list_projects(
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all research projects owned by the authenticated user using view `v_project_paper_stats`."""
    projects = (
        db.query(models.ResearchProject)
        .filter(models.ResearchProject.user_id == user.id)
        .order_by(models.ResearchProject.created_at.desc())
        .all()
    )

    stats_by_pid = list_user_project_stats(db, user.id) if projects else {}
    return [
        schemas.ProjectOut(
            id=p.id,
            user_id=p.user_id,
            topic=p.topic,
            status=p.status,
            filters=p.filters or {},
            corpus_version=p.corpus_version,
            paper_count=stats_by_pid.get(p.id, {}).get("total_papers", 0),
            created_at=p.created_at,
            updated_at=p.updated_at,
        )
        for p in projects
    ]


@router.get("/projects/{project_id}/stats")
def get_project_stats(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Read-only project corpus stats backed by `v_project_paper_stats` and `mv_field_growth`."""
    project = verify_project_ownership(project_id, user, db)
    return get_project_stats_from_view(db, project.id)


@router.post("/projects/{project_id}/stats/refresh")
def refresh_project_stats(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Refresh materialized view `mv_field_growth` and return updated project stats."""
    project = verify_project_ownership(project_id, user, db)
    refresh_field_growth_mv(db)
    return get_project_stats_from_view(db, project.id)


@router.get("/projects/{project_id}/ancestors")
def get_paper_ancestors(
    project_id: int,
    paper_id: int = Query(..., description="Target paper ID"),
    max_depth: int = Query(6, ge=1, le=10),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Traverse citation ancestors using PostgreSQL `WITH RECURSIVE` CTE."""
    project = verify_project_ownership(project_id, user, db)
    ancestors = get_citation_ancestors_recursive(db, project.id, paper_id, max_depth=max_depth)
    return {"project_id": project.id, "paper_id": paper_id, "ancestors": ancestors}


@router.get("/projects/{project_id}/cluster-representatives")
def get_cluster_representatives(
    project_id: int,
    top_n: int = Query(3, ge=1, le=10),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return top-N representative papers per cluster ranked via `RANK() OVER (PARTITION BY cluster_id ...)`."""
    project = verify_project_ownership(project_id, user, db)
    return {
        "project_id": project.id,
        "representatives": get_cluster_representatives_window(db, project.id, top_n=top_n),
    }


@router.get("/projects/{project_id}", response_model=schemas.ProjectOut)
def get_project(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get project details with server-side ownership verification."""
    project = verify_project_ownership(project_id, user, db)
    count = (
        db.query(models.ProjectPaper)
        .filter(models.ProjectPaper.project_id == project.id)
        .count()
    )
    return schemas.ProjectOut(
        id=project.id,
        user_id=project.user_id,
        topic=project.topic,
        status=project.status,
        filters=project.filters or {},
        corpus_version=project.corpus_version,
        paper_count=count,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


@router.delete("/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete project with storage cleanup and cascade."""
    project = verify_project_ownership(project_id, user, db)

    # Clean up stored files
    docs = db.query(models.PaperDocument).filter(models.PaperDocument.project_id == project.id).all()
    for d in docs:
        storage_service.delete_document(d.storage_path)

    db.delete(project)
    db.commit()
    return None


# ==============================================================================
# Discovery & Candidate Selection
# ==============================================================================

@router.post("/projects/{project_id}/discover", response_model=schemas.JobOut)
def trigger_discovery(
    project_id: int,
    limit: int = Query(25, ge=5, le=100),
    ranking_mode: str = Query("balanced", pattern="^(balanced|relevant|recent|citations)$"),
    year_min: int | None = Query(None),
    year_max: int | None = Query(None),
    oa_only: bool = Query(False),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Start academic discovery job across OpenAlex, Semantic Scholar, and arXiv."""
    project = verify_project_ownership(project_id, user, db)

    # Update project filters
    filters = project.filters or {}
    filters.update({
        "limit": limit,
        "ranking_mode": ranking_mode,
        "year_min": year_min,
        "year_max": year_max,
        "oa_only": oa_only,
    })
    project.filters = filters
    db.commit()

    job = JobService.create_job(db, job_type="discovery", project_id=project.id)

    # Launch background thread to run job execution
    thread = threading.Thread(target=JobService.execute_job, args=(job.id,), daemon=True)
    thread.start()

    return schemas.JobOut.model_validate(job)


@router.get("/projects/{project_id}/candidates", response_model=list[schemas.PaperOut])
def get_candidates(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve ranked candidate papers discovered for this project."""
    project = verify_project_ownership(project_id, user, db)

    entries = (
        db.query(models.ProjectPaper, models.Paper)
        .join(models.Paper, models.ProjectPaper.paper_id == models.Paper.id)
        .filter(models.ProjectPaper.project_id == project.id)
        .order_by(models.ProjectPaper.relevance_score.desc())
        .all()
    )

    out = []
    for pp, paper in entries:
        out.append(
            schemas.PaperOut(
                id=paper.id,
                doi=paper.doi,
                title=paper.title,
                abstract=paper.abstract,
                authors=paper.authors or [],
                year=paper.year,
                date=paper.date,
                venue=paper.venue,
                url=paper.url,
                oa_status=paper.oa_status,
                oa_pdf_url=paper.oa_pdf_url,
                citation_count=paper.citation_count,
                source_name=paper.source_name,
                abstract_only=pp.abstract_only,
                selected=pp.selected,
                processing_status=pp.processing_status,
                relevance_score=pp.relevance_score,
                score_components=pp.score_components or {},
            )
        )
    return out


@router.get("/projects/{project_id}/completeness")
def get_project_completeness(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Read-only corpus completeness estimation via Inclusion-Exclusion and Chapman capture-recapture."""
    project = verify_project_ownership(project_id, user, db)
    return CompletenessService().compute(db, project.id)


@router.post("/projects/{project_id}/select-candidates")
def select_candidates(
    project_id: int,
    data: schemas.CandidateSelectionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Select candidate papers for processing."""
    project = verify_project_ownership(project_id, user, db)

    project_papers = (
        db.query(models.ProjectPaper)
        .filter(models.ProjectPaper.project_id == project.id)
        .all()
    )

    selected_ids = set(data.paper_ids)
    for pp in project_papers:
        if data.select_all:
            pp.selected = True
        else:
            pp.selected = pp.paper_id in selected_ids

    db.commit()
    return {"ok": True, "selected_count": sum(1 for pp in project_papers if pp.selected)}


@router.post("/projects/{project_id}/process", response_model=schemas.JobOut)
def trigger_processing(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Start durable background job to process selected candidates."""
    project = verify_project_ownership(project_id, user, db)

    job = JobService.create_job(db, job_type="processing", project_id=project.id)

    # Launch background thread
    thread = threading.Thread(target=JobService.execute_job, args=(job.id,), daemon=True)
    thread.start()

    return schemas.JobOut.model_validate(job)


# ==============================================================================
# Graph & Research Corpus
# ==============================================================================

@router.get("/projects/{project_id}/papers", response_model=list[schemas.PaperOut])
def list_project_papers(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all papers indexed in the project corpus."""
    project = verify_project_ownership(project_id, user, db)

    entries = (
        db.query(models.ProjectPaper, models.Paper)
        .join(models.Paper, models.ProjectPaper.paper_id == models.Paper.id)
        .filter(models.ProjectPaper.project_id == project.id)
        .order_by(models.Paper.year.desc().nullslast())
        .all()
    )

    out = []
    for pp, paper in entries:
        out.append(
            schemas.PaperOut(
                id=paper.id,
                doi=paper.doi,
                title=paper.title,
                abstract=paper.abstract,
                authors=paper.authors or [],
                year=paper.year,
                date=paper.date,
                venue=paper.venue,
                url=paper.url,
                oa_status=paper.oa_status,
                oa_pdf_url=paper.oa_pdf_url,
                citation_count=paper.citation_count,
                source_name=paper.source_name,
                abstract_only=pp.abstract_only,
                selected=pp.selected,
                processing_status=pp.processing_status,
                relevance_score=pp.relevance_score,
                score_components=pp.score_components or {},
            )
        )
    return out


@router.get("/projects/{project_id}/graph", response_model=schemas.GraphOut)
def get_project_graph(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve NetworkX knowledge graph with distinct citation vs inferred edges."""
    project = verify_project_ownership(project_id, user, db)

    project_papers = (
        db.query(models.ProjectPaper, models.Paper)
        .join(models.Paper, models.ProjectPaper.paper_id == models.Paper.id)
        .filter(models.ProjectPaper.project_id == project.id)
        .all()
    )

    # Get clusters for node coloring
    members = (
        db.query(models.ClusterMember)
        .join(models.ResearchCluster, models.ClusterMember.cluster_id == models.ResearchCluster.id)
        .filter(models.ResearchCluster.project_id == project.id)
        .all()
    )
    cluster_map = {m.paper_id: m.cluster_id for m in members}

    # Compute PageRank centrality (cached per project_id + corpus_version)
    from app.services.research_graph import NetworkXGraphService
    G = NetworkXGraphService.build_project_graph(db, project.id)
    graph_analytics = NetworkXGraphService.analyze_graph(
        G, db=db, project_id=project.id, corpus_version=project.corpus_version
    )
    pagerank_map = graph_analytics.get("pagerank", {})
    betweenness_map = graph_analytics.get("betweenness", {})
    k_core_map = graph_analytics.get("k_core", {})
    burt_map = graph_analytics.get("burt_constraint", {})

    nodes = []
    for pp, paper in project_papers:
        authors_list = [a.get("name", "") for a in (paper.authors or []) if isinstance(a, dict)]
        nodes.append(
            schemas.GraphNode(
                id=paper.id,
                title=paper.title,
                year=paper.year,
                citation_count=paper.citation_count,
                abstract_only=pp.abstract_only,
                cluster_id=cluster_map.get(paper.id),
                authors_str=", ".join(authors_list[:3]),
                abstract=paper.abstract,
                venue=paper.venue,
                doi=paper.doi,
                url=paper.original_url or (f"https://doi.org/{paper.doi}" if paper.doi else None),
                pagerank=float(pagerank_map.get(paper.id, 0.0)),
                betweenness=float(betweenness_map.get(paper.id, 0.0)),
                k_core=int(k_core_map.get(paper.id, 0)),
                burt_constraint=burt_map.get(paper.id),
            )
        )

    relations = (
        db.query(models.PaperRelation)
        .filter(models.PaperRelation.project_id == project.id)
        .all()
    )

    # Preload shared reference labels for coupling edges if any coupling edge exists
    coupling_refs_by_pid: dict[int, dict[str, str]] = {}
    if any(r.relation_type == RELATION_COUPLING for r in relations):
        from app.services.relations import canonical_reference_key
        pids = [paper.id for _pp, paper in project_papers]
        if pids:
            ref_rows = (
                db.query(models.PaperReference)
                .filter(models.PaperReference.citing_paper_id.in_(pids))
                .all()
            )
            for rr in ref_rows:
                ck = canonical_reference_key(rr)
                if ck:
                    label = rr.doi or (rr.raw_reference[:90] if rr.raw_reference else ck)
                    coupling_refs_by_pid.setdefault(rr.citing_paper_id, {})[ck] = label

    edges = []
    for rel in relations:
        shared_refs: list[str] = []
        if rel.relation_type == RELATION_COUPLING:
            r_src = coupling_refs_by_pid.get(rel.source_id, {})
            r_tgt = coupling_refs_by_pid.get(rel.target_id, {})
            common_keys = set(r_src.keys()) & set(r_tgt.keys())
            shared_refs = [r_src[k] for k in sorted(common_keys)[:8]]

        edges.append(
            schemas.GraphEdge(
                id=rel.id,
                source=rel.source_id,
                target=rel.target_id,
                relation_type=rel.relation_type,
                layer=layer_for_relation(rel.relation_type),
                basis=rel.basis,
                score=rel.score,
                directed=(rel.relation_type == RELATION_CITES),
                shared_references=shared_refs,
            )
        )

    return schemas.GraphOut(
        nodes=nodes,
        edges=edges,
        total_nodes=len(nodes),
        total_edges=len(edges),
    )


@router.get("/projects/{project_id}/backbone")
def get_project_mst_backbone(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Compute Maximum Spanning Forest backbone of the similarity/relation graph using hand-built Kruskal MST (DS-1).
    Time Complexity: O(E log E), Space Complexity: O(V + E).
    """
    project = verify_project_ownership(project_id, user, db)
    from app.dsa.graph import Graph as DSAGraph
    from app.dsa.mst import kruskal_mst

    pids = [
        r[0]
        for r in (
            db.query(models.ProjectPaper.paper_id)
            .filter(models.ProjectPaper.project_id == project.id)
            .all()
        )
    ]
    graph = DSAGraph(directed=False)
    for pid in pids:
        graph.add_node(pid)

    relations = (
        db.query(models.PaperRelation)
        .filter(models.PaperRelation.project_id == project.id)
        .all()
    )
    for r in relations:
        graph.add_edge(r.source_id, r.target_id, weight=float(r.score or 0.0))

    mst_edges = kruskal_mst(graph, maximum=True)
    return {
        "project_id": project.id,
        "nodes": pids,
        "backbone_edges": [
            {"source": u, "target": v, "weight": round(w, 4)}
            for u, v, w in mst_edges
        ],
        "edge_count": len(mst_edges),
        "total_weight": round(sum(w for _, _, w in mst_edges), 4),
        "is_tree": len(mst_edges) == max(0, len(pids) - 1) if pids else True,
    }


@router.get("/projects/{project_id}/autocomplete")
def autocomplete_papers(
    project_id: int,
    q: str = Query("", min_length=0),
    limit: int = Query(10, ge=1, le=50),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Prefix-Trie autocomplete over paper titles and author names in the project."""
    project = verify_project_ownership(project_id, user, db)
    rows = (
        db.query(models.Paper.id, models.Paper.title, models.Paper.authors, models.Paper.year)
        .join(models.ProjectPaper, models.ProjectPaper.paper_id == models.Paper.id)
        .filter(models.ProjectPaper.project_id == project.id)
        .all()
    )
    trie = Trie()
    for pid, title, authors, year in rows:
        if title:
            trie.insert(title, {"type": "paper", "paper_id": pid, "title": title, "year": year})
        for a in (authors or []):
            if isinstance(a, dict) and a.get("name"):
                trie.insert(a["name"], {"type": "author", "paper_id": pid, "title": title, "year": year})
    return {"query": q, "results": trie.search_prefix(q, limit=limit)}


def _build_citation_dsa_dag(db: Session, project_id: int) -> tuple[DSAGraph, dict[int, models.Paper]]:
    """Build an acyclic hand-built DSAGraph over project citation edges."""
    entries = (
        db.query(models.ProjectPaper, models.Paper)
        .join(models.Paper, models.ProjectPaper.paper_id == models.Paper.id)
        .filter(models.ProjectPaper.project_id == project_id)
        .all()
    )
    paper_map = {paper.id: paper for _pp, paper in entries}
    dag = DSAGraph(directed=True)
    for pid, paper in paper_map.items():
        dag.add_node(pid, title=paper.title, year=paper.year)

    cites = (
        db.query(models.PaperRelation)
        .filter(
            models.PaperRelation.project_id == project_id,
            models.PaperRelation.relation_type == "cites",
        )
        .all()
    )
    for rel in cites:
        if rel.source_id == rel.target_id or rel.source_id not in paper_map or rel.target_id not in paper_map:
            continue
        dag.add_edge(rel.source_id, rel.target_id, weight=rel.score)
        if has_cycle(dag):
            dag._adj[rel.source_id].pop(rel.target_id, None)
    return dag, paper_map


@router.get("/projects/{project_id}/hasse")
def get_hasse_diagram(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Compute transitive reduction (Hasse diagram) and transitive closure over citation DAG."""
    project = verify_project_ownership(project_id, user, db)
    dag, paper_map = _build_citation_dsa_dag(db, project.id)
    hasse = transitive_reduction(dag)
    closure = transitive_closure(dag)

    hasse_edges = [{"from": u, "to": v} for u, v, _ in hasse.edges()]
    original_edges = {(u, v) for u, v, _ in dag.edges()}
    reduced_set = {(e["from"], e["to"]) for e in hasse_edges}
    redundant_edges = [{"from": u, "to": v} for (u, v) in sorted(original_edges - reduced_set)]

    return {
        "project_id": project.id,
        "node_count": len(paper_map),
        "citation_edge_count": len(original_edges),
        "hasse_edge_count": len(hasse_edges),
        "closure_edge_count": len(closure.edges()),
        "hasse_edges": hasse_edges,
        "redundant_edges_removed": redundant_edges,
    }


@router.get("/projects/{project_id}/reading-path")
def get_reading_path(
    project_id: int,
    paper_id: int = Query(..., description="Target paper ID"),
    n: int = Query(10, ge=1, le=50),
    max_hops: int = Query(3, ge=1, le=6),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return topological prerequisite reading path for target paper, ranked by citation-DAG PageRank."""
    project = verify_project_ownership(project_id, user, db)
    dag, paper_map = _build_citation_dsa_dag(db, project.id)
    if paper_id not in paper_map:
        raise HTTPException(status_code=404, detail=f"Paper {paper_id} not in project {project.id}")

    from app.services.research_graph import NetworkXGraphService
    G = NetworkXGraphService.build_project_graph(db, project.id)
    analytics = NetworkXGraphService.analyze_graph(
        G, db=db, project_id=project.id, corpus_version=project.corpus_version
    )
    pagerank = analytics.get("pagerank", {})

    steps = compute_reading_path(
        dag, target_paper_id=paper_id, pagerank=pagerank, max_hops=max_hops, max_papers=n
    )
    enriched = []
    for s in steps:
        p = paper_map.get(s["paper_id"])
        enriched.append({
            **s,
            "title": p.title if p else None,
            "year": p.year if p else None,
            "doi": p.doi if p else None,
        })
    return {
        "project_id": project.id,
        "target_paper_id": paper_id,
        "target_title": paper_map[paper_id].title,
        "steps": enriched,
    }


# ==============================================================================
# Clusters, Evolution & Gaps
# ==============================================================================

@router.get("/projects/{project_id}/clusters", response_model=list[schemas.ClusterOut])
def get_clusters(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve thematic clusters derived from pgvector embeddings."""
    project = verify_project_ownership(project_id, user, db)

    clusters = (
        db.query(models.ResearchCluster)
        .filter(models.ResearchCluster.project_id == project.id)
        .all()
    )

    out = []
    for c in clusters:
        members_query = (
            db.query(models.ClusterMember, models.Paper)
            .join(models.Paper, models.ClusterMember.paper_id == models.Paper.id)
            .filter(models.ClusterMember.cluster_id == c.id)
            .all()
        )
        member_outs = [
            schemas.ClusterMemberOut(
                paper_id=p.id,
                title=p.title,
                year=p.year,
                membership_score=cm.membership_score,
            )
            for cm, p in members_query
        ]
        out.append(
            schemas.ClusterOut(
                id=c.id,
                label=c.label,
                algorithm=c.algorithm,
                params=c.params or {},
                representative_paper_ids=c.representative_paper_ids or [],
                year_distribution=c.year_distribution or {},
                member_count=len(member_outs),
                members=member_outs,
            )
        )
    return out


@router.post("/projects/{project_id}/recluster", response_model=list[schemas.ClusterOut])
@router.post("/projects/{project_id}/clusters/recompute", response_model=list[schemas.ClusterOut])
def recompute_clusters(
    project_id: int,
    algorithm: str = Query("leiden", pattern="^(leiden|agglomerative)$"),
    resolution: float = Query(1.0, ge=0.2, le=3.0),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Recompute thematic clusters using Leiden community detection or cosine Agglomerative."""
    project = verify_project_ownership(project_id, user, db)
    ClusteringService().cluster_project(
        db, project_id=project.id, algorithm=algorithm, resolution=resolution
    )
    return get_clusters(project_id=project.id, user=user, db=db)


@router.get("/projects/{project_id}/evolution", response_model=schemas.EvolutionOut)
def get_evolution(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve evolution analysis across citation timeline, method changes, and findings."""
    project = verify_project_ownership(project_id, user, db)
    evolution_service = EvolutionService()
    res = evolution_service.generate_evolution(db, project.id)
    return schemas.EvolutionOut(
        citation_timeline=res.get("citation_timeline", []),
        method_progression=res.get("method_progression", []),
        finding_dynamics=res.get("finding_dynamics", []),
        phases=res.get("phases", []),
        transitions=res.get("transitions", []),
        focus_trends=res.get("focus_trends", {}),
        key_insights=res.get("key_insights", []),
        time_range=res.get("time_range", {}),
        total_papers=res.get("total_papers", 0),
        paper_stream=res.get("paper_stream", []),
        annual_milestones=res.get("annual_milestones", []),
        citation_backbone=res.get("citation_backbone", {}),
    )


@router.get("/projects/{project_id}/facts/coverage")
def get_facts_coverage(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return fact extraction status coverage for the project."""
    project = verify_project_ownership(project_id, user, db)
    paper_ids = [
        r[0]
        for r in db.query(models.ProjectPaper.paper_id)
        .filter(models.ProjectPaper.project_id == project.id)
        .all()
    ]
    total = len(paper_ids)
    if total == 0:
        return {
            "total_papers": 0,
            "extracted_count": 0,
            "not_stated_count": 0,
            "source_limited_count": 0,
            "failed_count": 0,
            "pending_count": 0,
            "coverage_percent": 0.0,
        }

    facts = db.query(models.PaperFact).filter(models.PaperFact.paper_id.in_(paper_ids)).all()
    status_counts = Counter(getattr(f, "status", "pending") for f in facts)
    pending_count = total - len(facts) + status_counts.get("pending", 0)
    extracted_count = status_counts.get("extracted", 0)
    not_stated_count = status_counts.get("not_stated", 0)
    source_limited_count = status_counts.get("source_limited", 0)
    failed_count = status_counts.get("failed", 0)

    resolved = extracted_count + not_stated_count + source_limited_count
    coverage_percent = round((resolved / total) * 100, 1)

    return {
        "total_papers": total,
        "extracted_count": extracted_count,
        "not_stated_count": not_stated_count,
        "source_limited_count": source_limited_count,
        "failed_count": failed_count,
        "pending_count": pending_count,
        "coverage_percent": coverage_percent,
    }


@router.post("/projects/{project_id}/facts/reextract")
def reextract_facts(
    project_id: int,
    only_missing: bool = Query(True),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Re-extract structured facts for project papers."""
    project = verify_project_ownership(project_id, user, db)
    paper_ids = [
        r[0]
        for r in db.query(models.ProjectPaper.paper_id)
        .filter(models.ProjectPaper.project_id == project.id)
        .all()
    ]
    if only_missing:
        existing_extracted_pids = set(
            r[0]
            for r in db.query(models.PaperFact.paper_id)
            .filter(
                models.PaperFact.paper_id.in_(paper_ids),
                models.PaperFact.status == "extracted",
            )
            .all()
        )
        target_ids = [pid for pid in paper_ids if pid not in existing_extracted_pids]
    else:
        target_ids = paper_ids

    fact_svc = FactExtractionService()
    reextracted = 0
    for pid in target_ids:
        try:
            fact_svc.extract_paper_facts(db, paper_id=pid, project_id=project.id)
            reextracted += 1
        except Exception as exc:
            logger.warning("Fact re-extraction error on paper %d: %s", pid, exc)

    return {"reextracted_count": reextracted, "total_target": len(target_ids)}


@router.post("/projects/{project_id}/gaps/detect", response_model=schemas.JobOut)
def detect_gaps_job(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Enqueue durable background job to detect evidence-backed research gaps."""
    project = verify_project_ownership(project_id, user, db)
    job = JobService.create_job(db, job_type="gaps_detect", project_id=project.id)
    thread = threading.Thread(target=JobService.execute_job, args=(job.id,), daemon=True)
    thread.start()
    return schemas.JobOut.model_validate(job)


@router.get("/projects/{project_id}/gaps", response_model=list[schemas.GapOut])
def get_gaps(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Read-only retrieval of persisted candidate research gaps (zero side effects)."""
    project = verify_project_ownership(project_id, user, db)

    gaps = (
        db.query(models.ResearchGap)
        .filter(models.ResearchGap.project_id == project.id)
        .order_by(models.ResearchGap.evidence_strength.desc())
        .all()
    )

    return [
        schemas.GapOut(
            id=g.id,
            gap_statement=g.gap_statement,
            why_it_matters=g.why_it_matters,
            gap_type=g.gap_type,
            supporting_evidence=g.supporting_evidence or [],
            counter_evidence=g.counter_evidence or [],
            corpus_cannot_establish=g.corpus_cannot_establish,
            suggested_research_question=g.suggested_research_question,
            suggested_validation=g.suggested_validation,
            score_components=g.score_components or {},
            evidence_strength=g.evidence_strength,
            external_verification=g.external_verification or {},
            matrix_cell=getattr(g, "matrix_cell", None),
            status=getattr(g, "status", "candidate"),
            user_feedback=g.user_feedback,
            created_at=g.created_at,
        )
        for g in gaps
    ]


@router.get("/projects/{project_id}/gap-matrix")
def get_gap_matrix(
    project_id: int,
    min_support: int = Query(2, ge=1, le=10),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Read-only normalized Method x Task/Dataset bipartite matrix with PMI and hypergeometric p-values."""
    project = verify_project_ownership(project_id, user, db)
    rows = (
        db.query(models.PaperFact, models.Paper.title)
        .join(models.ProjectPaper, models.ProjectPaper.paper_id == models.PaperFact.paper_id)
        .join(models.Paper, models.Paper.id == models.PaperFact.paper_id)
        .filter(models.ProjectPaper.project_id == project.id)
        .all()
    )
    return build_method_task_matrix([(f.paper_id, title, f) for f, title in rows], min_support=min_support)


@router.post("/gaps/{gap_id}/feedback")
def submit_gap_feedback(
    gap_id: int,
    data: schemas.GapFeedbackRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Record user feedback on candidate research gap."""
    gaps_service = GapsService()
    gap = gaps_service.record_feedback(db, gap_id=gap_id, feedback=data.feedback)
    if not gap:
        raise HTTPException(status_code=404, detail="Research gap not found")
    return {"ok": True, "feedback": gap.user_feedback}


# ==============================================================================
# Literature Review & BibTeX
# ==============================================================================

@router.get("/projects/{project_id}/literature-review", response_model=schemas.LiteratureReviewOut)
def get_literature_review(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve existing grounded literature review if previously generated."""
    project = verify_project_ownership(project_id, user, db)
    review = (
        db.query(models.LiteratureReview)
        .filter(models.LiteratureReview.project_id == project.id)
        .order_by(models.LiteratureReview.created_at.desc())
        .first()
    )
    if not review:
        raise HTTPException(status_code=404, detail="No literature review generated yet for this project")
    return schemas.LiteratureReviewOut(
        id=review.id,
        corpus_version=review.corpus_version,
        sections=review.sections or [],
        verification_status=review.verification_status,
        created_at=review.created_at,
    )


@router.post("/projects/{project_id}/literature-review", response_model=schemas.LiteratureReviewOut)
def generate_literature_review(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate or retrieve grounded literature review."""
    project = verify_project_ownership(project_id, user, db)
    review_service = LiteratureReviewService()
    try:
        review = review_service.generate_review(db, project_id=project.id)
        return schemas.LiteratureReviewOut(
            id=review.id,
            corpus_version=review.corpus_version,
            sections=review.sections or [],
            verification_status=review.verification_status,
            created_at=review.created_at,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/projects/{project_id}/bibtex")
def export_bibtex(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Export verified BibTeX file from stored paper metadata."""
    project = verify_project_ownership(project_id, user, db)
    review_service = LiteratureReviewService()
    bibtex_str = review_service.generate_bibtex(db, project_id=project.id)
    return {"bibtex": bibtex_str}


# ==============================================================================
# RAG Chat
# ==============================================================================

@router.post("/projects/{project_id}/chat", response_model=schemas.ChatResponse)
def chat_with_corpus(
    project_id: int,
    data: schemas.ChatRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Query research corpus with hybrid retrieval and passage-attributed citations."""
    project = verify_project_ownership(project_id, user, db)
    chat_service = ChatService()
    try:
        res = chat_service.query_rag(
            db=db,
            project_id=project.id,
            question=data.question,
            session_id=data.session_id,
            paper_id_filter=data.paper_id_filter,
        )
        return schemas.ChatResponse(
            session_id=res["session_id"],
            answer=res["answer"],
            citations=res.get("citations", []),
            retrieved_count=res.get("retrieved_count", 0),
        )
    except Exception as exc:
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Chat retrieval failed: {str(exc)}",
        )


# ==============================================================================
# Upload & Comparison
# ==============================================================================

@router.post("/projects/{project_id}/upload", response_model=schemas.PaperAnalysisOut)
async def upload_and_compare(
    project_id: int,
    file: UploadFile = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Upload user paper, extract full text, and run comparative gap/novelty report against corpus."""
    project = verify_project_ownership(project_id, user, db)

    content = await file.read()
    storage_path, sha256_hash, file_size = storage_service.save_document(content, project_id=project.id)

    pdf_service = PDFProcessingService()
    extracted = pdf_service.process_pdf_bytes(content)

    doc_row = (
        db.query(models.PaperDocument)
        .filter(models.PaperDocument.sha256 == sha256_hash)
        .first()
    )
    if not doc_row:
        doc_row = models.PaperDocument(
            project_id=project.id,
            storage_path=storage_path,
            sha256=sha256_hash,
            pages=extracted.total_pages,
            bytes=file_size,
            source="uploaded",
        )
        db.add(doc_row)
        db.commit()
        db.refresh(doc_row)

    compare_service = CompareService()
    analysis = compare_service.compare_uploaded_paper(
        db=db,
        project_id=project.id,
        extracted=extracted,
        document_id=doc_row.id,
    )

    return schemas.PaperAnalysisOut(
        id=analysis.id,
        paper_title=analysis.paper_title,
        report=analysis.report or {},
        evidence_rows=analysis.evidence_rows or [],
        created_at=analysis.created_at,
    )


@router.get("/projects/{project_id}/analyses", response_model=list[schemas.PaperAnalysisOut])
def list_analyses(
    project_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List comparative reports for uploaded papers."""
    project = verify_project_ownership(project_id, user, db)
    analyses = (
        db.query(models.PaperAnalysis)
        .filter(models.PaperAnalysis.project_id == project.id)
        .order_by(models.PaperAnalysis.created_at.desc())
        .all()
    )
    return [
        schemas.PaperAnalysisOut(
            id=a.id,
            paper_title=a.paper_title,
            report=a.report or {},
            evidence_rows=a.evidence_rows or [],
            created_at=a.created_at,
        )
        for a in analyses
    ]


# ==============================================================================
# Jobs
# ==============================================================================

@router.get("/jobs/{job_id}", response_model=schemas.JobOut)
def get_job_status(
    job_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Poll status of background discovery or processing job."""
    job = db.query(models.ResearchJob).filter(models.ResearchJob.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.project_id:
        verify_project_ownership(job.project_id, user, db)

    return schemas.JobOut.model_validate(job)
