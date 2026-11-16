import { BookOpen, FolderPlus, Layers, Plus, Trash2, ArrowRight } from "lucide-react";
import { useEffect, useState } from "react";
import { api, Project, ProjectStats } from "../lib/api";

export function DashboardPage({
  activeProject,
  onSelectProject,
}: {
  activeProject: Project | null;
  onSelectProject: (p: Project) => void;
}) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [activeStats, setActiveStats] = useState<ProjectStats | null>(null);
  const [loading, setLoading] = useState(true);
  const [takingLong, setTakingLong] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [topicInput, setTopicInput] = useState("");
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    loadProjects();
  }, []);

  useEffect(() => {
    let timer: any;
    if (loading) {
      timer = setTimeout(() => {
        setTakingLong(true);
      }, 3500);
    } else {
      setTakingLong(false);
    }
    return () => clearTimeout(timer);
  }, [loading]);

  useEffect(() => {
    if (!activeProject) {
      setActiveStats(null);
      return;
    }
    api.projects.stats(activeProject.id).then(setActiveStats).catch(() => setActiveStats(null));
  }, [activeProject?.id]);

  async function loadProjects() {
    setLoading(true);
    setError(null);
    try {
      const data = await api.projects.list();
      setProjects(data);
    } catch (err: any) {
      setError(err?.message || "Failed to load research projects.");
    } finally {
      setLoading(false);
    }
  }

  async function createProject(e: React.FormEvent) {
    e.preventDefault();
    if (!topicInput.trim()) return;
    setCreating(true);
    setError(null);
    try {
      const newProj = await api.projects.create(topicInput.trim());
      setTopicInput("");
      await loadProjects();
      onSelectProject(newProj);
    } catch (err: any) {
      setError(err?.message || "Failed to create research project.");
    } finally {
      setCreating(false);
    }
  }

  async function deleteProject(id: number) {
    if (!confirm("Are you sure you want to delete this research project and all its indexed literature?")) {
      return;
    }
    try {
      await api.projects.delete(id);
      loadProjects();
    } catch (err: any) {
      alert(err?.message || "Failed to delete project.");
    }
  }

  return (
    <section className="page" style={{ maxWidth: 1000, margin: "0 auto", paddingBottom: 60 }}>
      <header className="pageHeader">
        <h1>Research Projects Dashboard</h1>
        <p>
          Organize your scholarly investigations. Every project maintains its own isolated literature corpus,
          evidence graph, extracted facts, and research gaps in Supabase.
        </p>
      </header>

      {/* Create Project Form */}
      <form onSubmit={createProject} className="panel" style={{ padding: 24, marginBottom: 32 }}>
        <h2 style={{ fontSize: 18, marginBottom: 8, display: "flex", alignItems: "center", gap: 8 }}>
          <FolderPlus size={20} color="#2563eb" /> Start a New Research Project
        </h2>
        <p style={{ color: "#64748b", fontSize: 13, marginBottom: 16 }}>
          Enter any research domain or specific scientific topic (e.g. "CRISPR gene drive biosafety", "zero-knowledge verifiable computation", "quantum error correction").
        </p>
        <div style={{ display: "flex", gap: 12 }}>
          <input
            type="text"
            value={topicInput}
            onChange={(e) => setTopicInput(e.target.value)}
            placeholder="e.g. Photovoltaic perovskite degradation mechanisms..."
            style={{
              flex: 1,
              padding: "10px 14px",
              borderRadius: 6,
              border: "1px solid #cbd5e1",
              fontSize: 14,
            }}
            disabled={creating}
          />
          <button
            type="submit"
            disabled={creating || !topicInput.trim()}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 6,
              padding: "10px 20px",
              background: "#2563eb",
              color: "white",
              border: "none",
              borderRadius: 6,
              fontWeight: 500,
              cursor: "pointer",
            }}
          >
            <Plus size={16} /> {creating ? "Creating..." : "Create Project"}
          </button>
        </div>
      </form>

      {error && (
        <div style={{ marginBottom: 24, padding: 16, background: "#fee2e2", color: "#991b1b", borderRadius: 8 }}>
          <strong>Error:</strong> {error}
        </div>
      )}

      {/* T15 Active Project DBMS Stats Card (backed by v_project_paper_stats & mv_field_growth) */}
      {activeProject && activeStats && (
        <div className="panel" style={{ padding: 18, marginBottom: 24 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 10 }}>
            <strong style={{ fontSize: 14, color: "#0f172a" }}>
              Active Workspace Telemetry: {activeProject.topic}
            </strong>
            <span style={{ fontSize: 11, color: "#64748b" }}>Corpus v{activeStats.corpus_version}</span>
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(130px, 1fr))", gap: 10 }}>
            <div style={{ background: "#f8fafc", padding: "8px 10px", borderRadius: 6, border: "1px solid #e2e8f0" }}>
              <div style={{ fontSize: 10, color: "#64748b" }}>Total Indexed</div>
              <div style={{ fontSize: 17, fontWeight: 700 }}>{activeStats.total_papers}</div>
            </div>
            <div style={{ background: "#f8fafc", padding: "8px 10px", borderRadius: 6, border: "1px solid #e2e8f0" }}>
              <div style={{ fontSize: 10, color: "#64748b" }}>Selected / Processed</div>
              <div style={{ fontSize: 17, fontWeight: 700 }}>{activeStats.selected_papers} / {activeStats.processed_papers}</div>
            </div>
            <div style={{ background: "#f8fafc", padding: "8px 10px", borderRadius: 6, border: "1px solid #e2e8f0" }}>
              <div style={{ fontSize: 10, color: "#64748b" }}>Avg Citations</div>
              <div style={{ fontSize: 17, fontWeight: 700 }}>{activeStats.avg_citation_count}</div>
            </div>
            <div style={{ background: "#f8fafc", padding: "8px 10px", borderRadius: 6, border: "1px solid #e2e8f0" }}>
              <div style={{ fontSize: 10, color: "#64748b" }}>Year Span</div>
              <div style={{ fontSize: 17, fontWeight: 700 }}>{activeStats.min_year && activeStats.max_year ? `${activeStats.min_year}–${activeStats.max_year}` : "—"}</div>
            </div>
          </div>
        </div>
      )}

      {/* Projects Grid */}
      <div>
        <h2 style={{ fontSize: 18, marginBottom: 16, display: "flex", alignItems: "center", gap: 8 }}>
          <Layers size={20} /> Your Active Workspaces ({projects.length})
        </h2>

        {loading ? (
          <div style={{ padding: 32, textAlign: "center", background: "white", borderRadius: 8, border: "1px solid #e2e8f0" }}>
            <div style={{ display: "inline-block", width: 28, height: 28, border: "3px solid #cbd5e1", borderTopColor: "#2563eb", borderRadius: "50%", animation: "spin 1s linear infinite", marginBottom: 12 }} />
            <p style={{ color: "#1e293b", fontWeight: 600, fontSize: 14, margin: "0 0 6px" }}>
              Loading research projects...
            </p>
            {takingLong && (
              <p style={{ color: "#64748b", fontSize: 12, margin: "0 auto", maxWidth: 460, lineHeight: 1.5 }}>
                Connecting to backend instance on Render. Free-tier cloud instances automatically sleep during inactivity and take ~45–60 seconds to wake up on the first request.
              </p>
            )}
            <div style={{ marginTop: 14 }}>
              <button
                onClick={loadProjects}
                style={{
                  padding: "6px 14px",
                  background: "#f1f5f9",
                  border: "1px solid #cbd5e1",
                  borderRadius: 6,
                  fontSize: 12,
                  cursor: "pointer",
                  color: "#334155",
                  fontWeight: 500,
                }}
              >
                Retry Connection
              </button>
            </div>
          </div>
        ) : error ? (
          <div style={{ padding: 24, background: "#fee2e2", border: "1px solid #fecaca", borderRadius: 8, textAlign: "center" }}>
            <p style={{ color: "#991b1b", fontWeight: 600, margin: "0 0 10px" }}>{error}</p>
            <button
              onClick={loadProjects}
              style={{
                padding: "8px 18px",
                background: "#dc2626",
                color: "white",
                border: "none",
                borderRadius: 6,
                fontWeight: 600,
                fontSize: 13,
                cursor: "pointer",
              }}
            >
              Retry
            </button>
          </div>
        ) : projects.length === 0 ? (
          <article className="panel" style={{ padding: 32, textAlign: "center", color: "#64748b" }}>
            <BookOpen size={36} style={{ margin: "0 auto 12px", opacity: 0.5 }} />
            <h3 style={{ fontSize: 16, color: "#1e293b", margin: "0 0 6px" }}>No research projects yet</h3>
            <p style={{ fontSize: 13, margin: 0 }}>
              Create your first project above to begin discovering and analyzing literature.
            </p>
          </article>
        ) : (
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))", gap: 16 }}>
            {projects.map((p) => {
              const isSelected = activeProject?.id === p.id;
              return (
                <article
                  key={p.id}
                  className="panel"
                  style={{
                    padding: 20,
                    border: isSelected ? "2px solid #2563eb" : "1px solid #e2e8f0",
                    background: isSelected ? "#eff6ff" : "white",
                    display: "flex",
                    flexDirection: "column",
                    justifyContent: "space-between",
                  }}
                >
                  <div>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", marginBottom: 8 }}>
                      <span
                        style={{
                          fontSize: 11,
                          fontWeight: 600,
                          padding: "2px 8px",
                          borderRadius: 12,
                          background: isSelected ? "#dbeafe" : "#f1f5f9",
                          color: isSelected ? "#1d4ed8" : "#475569",
                        }}
                      >
                        Project #{p.id}
                      </span>
                      <button
                        onClick={() => deleteProject(p.id)}
                        style={{ background: "none", border: "none", color: "#94a3b8", cursor: "pointer" }}
                        title="Delete project"
                      >
                        <Trash2 size={16} />
                      </button>
                    </div>
                    <h3 style={{ fontSize: 16, fontWeight: 600, margin: "0 0 8px", color: "#0f172a" }}>
                      {p.topic}
                    </h3>
                    <div style={{ fontSize: 12, color: "#64748b", marginBottom: 16 }}>
                      {p.paper_count} papers indexed · Corpus v{p.corpus_version}
                    </div>
                  </div>

                  <button
                    onClick={() => onSelectProject(p)}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      gap: 6,
                      padding: "8px 14px",
                      background: isSelected ? "#2563eb" : "#f8fafc",
                      color: isSelected ? "white" : "#1e293b",
                      border: isSelected ? "none" : "1px solid #cbd5e1",
                      borderRadius: 6,
                      fontSize: 13,
                      fontWeight: 500,
                      cursor: "pointer",
                    }}
                  >
                    {isSelected ? "Active Workspace" : "Open Workspace"} <ArrowRight size={14} />
                  </button>
                </article>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
}
