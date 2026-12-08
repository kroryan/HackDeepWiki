'use client';

import React, { useCallback, useMemo } from 'react';
import Mermaid from '@/components/Mermaid';
import { GraphData, GraphNode } from './types';
import { SEVERITY_COLORS, PACKAGE_GROUP_COLORS, REACHABILITY_INFO, DIM_COLOR } from './config/colors';
import { capGraph } from './config/cap';

interface Props {
  graph: GraphData;
  height?: number | string;
  onNodeClick?: (node: GraphNode) => void;
}

export const MAX_CVE_NODES_2D = 40; // keep the mermaid diagram readable
export const HARD_NODE_CAP_2D = 250;

/**
 * Renders the vulnerability graph as a Mermaid flowchart (always available,
 * no extra deps). Used both as a standalone "2D" view and as the automatic
 * fallback when the 3D view can't load. Nodes are clickable like in 3D.
 */
export default function VulnGraph2D({ graph: graphIn, height = 460, onNodeClick }: Props) {
  const capped = useMemo(() => capGraph(graphIn, MAX_CVE_NODES_2D, HARD_NODE_CAP_2D), [graphIn]);
  const chart = useMemo(() => buildMermaid(capped.graph), [capped]);
  const bySid = useMemo(() => {
    const map = new Map<string, GraphNode>();
    for (const n of capped.graph.nodes) map.set(sanitizeId(n.id), n);
    return map;
  }, [capped]);

  // Mermaid renders each node as <g class="node" id="flowchart-<sid>-<n>">;
  // one delegated listener maps a click back to the graph node.
  const handleClick = useCallback((event: React.MouseEvent<HTMLDivElement>) => {
    if (!onNodeClick) return;
    const el = (event.target as Element).closest?.('g.node');
    if (!el) return;
    // mermaid 11 sets data-id to the source id; older builds only encode it
    // in the DOM id ("[prefix-]flowchart-<sid>-<n>").
    const dataId = el.getAttribute('data-id') || '';
    const match = `-${el.id}`.match(/-(n[A-Za-z0-9_]+)-\d+$/);
    const node = bySid.get(dataId) || (match ? bySid.get(match[1]) : undefined);
    if (node) onNodeClick(node);
  }, [bySid, onNodeClick]);

  if (!capped.graph.nodes.length) {
    return (
      <div className="flex items-center justify-center text-[var(--muted)] text-sm"
           style={{ height }}>
        No graph data available.
      </div>
    );
  }

  return (
    <div
      style={{ height }}
      onClick={handleClick}
      className={`overflow-auto rounded-md border border-[var(--border-color)] bg-[var(--card-bg)] p-2 ${onNodeClick ? '[&_g.node]:cursor-pointer' : ''}`}
    >
      <Mermaid chart={chart} zoomingEnabled />
    </div>
  );
}

export function sanitizeId(id: string): string {
  return 'n' + id.replace(/[^A-Za-z0-9]/g, '_');
}

function buildMermaid(graph: GraphData): string {
  const lines: string[] = ['graph LR'];
  for (const node of graph.nodes) lines.push(`  ${nodeLine(node)}`);
  for (const link of graph.links) {
    lines.push(`  ${sanitizeId(link.source)} -->|${link.label}| ${sanitizeId(link.target)}`);
  }

  lines.push(`  classDef crit fill:${SEVERITY_COLORS.CRITICAL},color:#fff,stroke:#7f1d1d;`);
  lines.push(`  classDef high fill:${SEVERITY_COLORS.HIGH},color:#fff,stroke:#7f1d1d;`);
  lines.push(`  classDef med fill:${SEVERITY_COLORS.MEDIUM},color:#000,stroke:#78350f;`);
  lines.push(`  classDef low fill:${SEVERITY_COLORS.LOW},color:#fff,stroke:#14532d;`);
  lines.push(`  classDef unk fill:${SEVERITY_COLORS.UNKNOWN},color:#fff,stroke:#334155;`);
  lines.push(`  classDef pkg fill:${PACKAGE_GROUP_COLORS.dependency},color:#fff,stroke:#1e3a8a;`);
  lines.push(`  classDef pkgclient fill:${PACKAGE_GROUP_COLORS.client},color:#000,stroke:#0c4a6e;`);
  lines.push(`  classDef pkgserver fill:${PACKAGE_GROUP_COLORS.server},color:#fff,stroke:#312e81;`);
  lines.push(`  classDef dim fill:${DIM_COLOR},color:#e2e8f0,stroke:#334155,stroke-dasharray:4 3;`);
  lines.push(`  classDef cwe fill:#a855f7,color:#fff,stroke:#581c87;`);
  lines.push(`  classDef fix fill:#22c55e,color:#fff,stroke:#14532d;`);
  lines.push(`  classDef file fill:#94a3b8,color:#000,stroke:#334155;`);
  lines.push(`  classDef site fill:#e2e8f0,color:#000,stroke:#334155;`);
  lines.push(`  classDef tech fill:#3b82f6,color:#fff,stroke:#1e3a8a;`);
  lines.push(`  classDef cat fill:#a855f7,color:#fff,stroke:#581c87;`);
  lines.push(`  classDef finding fill:#f59e0b,color:#000,stroke:#78350f;`);

  for (const node of graph.nodes) {
    lines.push(`  class ${sanitizeId(node.id)} ${classFor(node)};`);
  }
  return lines.join('\n');
}

function classFor(node: GraphNode): string {
  if (node.reachability && REACHABILITY_INFO[node.reachability]?.dim
      && (node.type === 'cve' || node.type === 'package')) return 'dim';
  switch (node.type) {
    case 'cve':
    case 'finding':
      return node.severity === 'CRITICAL' ? 'crit'
        : node.severity === 'HIGH' ? 'high'
        : node.severity === 'MEDIUM' ? 'med'
        : node.severity === 'LOW' ? 'low' : 'unk';
    case 'package':
      return node.group === 'client' ? 'pkgclient' : node.group === 'server' ? 'pkgserver' : 'pkg';
    case 'technology':
      return 'tech';
    case 'category':
      return 'cat';
    default:
      return node.type;
  }
}

function nodeLine(node: GraphNode): string {
  const sid = sanitizeId(node.id);
  const label = escapeMermaid(node.label);
  const marker = node.reachability ? REACHABILITY_INFO[node.reachability]?.marker : '';
  const m = marker ? `${marker} ` : '';
  if (node.type === 'cve') {
    const sev = node.severity || 'UNKNOWN';
    const cvss = node.cvss_score != null ? ` ${node.cvss_score.toFixed(1)}` : '';
    return `${sid}["${m}🔴 ${label}<br/>${sev}${cvss}"]`;
  }
  if (node.type === 'finding') {
    return `${sid}["⚠️ ${label}<br/>${node.severity || 'UNKNOWN'}"]`;
  }
  if (node.type === 'package') {
    const count = node.cve_count ? `<br/>${node.cve_count} CVE${node.cve_count === 1 ? '' : 's'}` : '';
    const traits = [node.direct === false ? 'transitive' : '', node.dev ? 'dev' : ''].filter(Boolean).join(' · ');
    return `${sid}["${m}📦 ${label}${count}${traits ? ` · ${traits}` : ''}"]`;
  }
  if (node.type === 'cwe') {
    return `${sid}["🏷️ ${label}${node.title ? `<br/>${escapeMermaid(node.title)}` : ''}"]`;
  }
  if (node.type === 'fix') return `${sid}["🛡️ ${label}"]`;
  if (node.type === 'site') return `${sid}["🌐 ${label}"]`;
  if (node.type === 'technology') return `${sid}["🧩 ${label}"]`;
  if (node.type === 'category') return `${sid}["🗂️ ${label}"]`;
  return `${sid}["📁 ${label}"]`;
}

function escapeMermaid(s: string): string {
  // mermaid node text with htmlLabels: escape quotes and brackets
  return (s || '').replace(/"/g, "'").replace(/[<>]/g, (c) => (c === '<' ? '&lt;' : '&gt;'));
}
