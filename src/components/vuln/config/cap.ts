// Shared node budget for the 2D and 3D graph views. Both used to cut the graph
// silently; this returns what was hidden so the UI can say so.

import { GraphData, GraphNode, Severity } from '../types';

const SEV_RANK: Record<Severity, number> = { CRITICAL: 0, HIGH: 1, MEDIUM: 2, LOW: 3, UNKNOWN: 4 };
// Lowest-priority first when the hard cap still has to drop nodes.
const DROP_PRIORITY = ['file', 'cwe', 'fix', 'finding', 'package'];

export interface CappedGraph {
  graph: GraphData;
  total: number;
  hidden: Record<string, number>; // node type -> hidden count
}

export function capGraph(graphIn: GraphData | null | undefined, maxCves: number, hardCap: number): CappedGraph {
  const graph: GraphData = { nodes: graphIn?.nodes ?? [], links: graphIn?.links ?? [] };
  const cves = graph.nodes
    .filter((n) => n.type === 'cve')
    .sort((a, b) => SEV_RANK[a.severity || 'UNKNOWN'] - SEV_RANK[b.severity || 'UNKNOWN']);
  const keep = new Set<string>(graph.nodes.filter((n) => n.type !== 'cve').map((n) => n.id));
  for (const n of cves.slice(0, maxCves)) keep.add(n.id);

  if (keep.size > hardCap) {
    const byId = new Map(graph.nodes.map((n) => [n.id, n]));
    for (const type of DROP_PRIORITY) {
      if (keep.size <= hardCap) break;
      for (const id of Array.from(keep)) {
        if (keep.size <= hardCap) break;
        if (byId.get(id)?.type === type) keep.delete(id);
      }
    }
  }

  const hidden: Record<string, number> = {};
  for (const n of graph.nodes) {
    if (!keep.has(n.id)) hidden[n.type] = (hidden[n.type] || 0) + 1;
  }
  return {
    graph: {
      nodes: graph.nodes.filter((n) => keep.has(n.id)),
      links: graph.links.filter((l) => keep.has(l.source) && keep.has(l.target)),
    },
    total: graph.nodes.length,
    hidden,
  };
}

export function hiddenSummary(capped: CappedGraph): string {
  const parts = Object.entries(capped.hidden).map(([type, n]) => `${n} ${type}`);
  if (!parts.length) return '';
  return `Showing ${capped.graph.nodes.length} of ${capped.total} nodes (hidden: ${parts.join(', ')}; the lowest-severity CVEs and least important nodes go first).`;
}

export type { GraphNode };

// 3D view budget (WebGL backstop) -- shared with the wrapper's notice.
export const MAX_CVES_3D = 250;
export const HARD_NODE_CAP_3D = 400;
