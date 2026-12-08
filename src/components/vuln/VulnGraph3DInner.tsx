'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import ForceGraph3D, { ForceGraphMethods, NodeObject, LinkObject } from 'react-force-graph-3d';
import { forceCollide } from 'd3-force-3d';
import SpriteText from 'three-spritetext';
import { GraphData, GraphNode, Severity } from './types';
import {
  SEVERITY_COLORS, NODE_COLORS, PACKAGE_GROUP_COLORS, REACHABILITY_INFO, DIM_COLOR,
} from './config/colors';
import { capGraph, MAX_CVES_3D, HARD_NODE_CAP_3D } from './config/cap';
import {
  cveNodeRadius, packageNodeRadius, FILE_NODE_SIZE, CWE_NODE_SIZE, FIX_NODE_SIZE,
  SITE_NODE_SIZE, CATEGORY_NODE_SIZE, TECH_NODE_SIZE,
} from './config/sizes';
import { GRAPH_CONFIG, CAMERA_DISTANCE } from './config/graph';

interface Props {
  graph: GraphData;
  onNodeClick?: (node: GraphNode) => void;
  height?: number | string;
}

// Minimal local typings for the force-graph runtime objects (the library's
// own types are loose; we only use a handful of fields).
interface FGNode {
  id: string;
  type?: string;
  severity?: Severity | null;
  cvss_score?: number | null;
  cve_count?: number | null;
  label?: string;
  __raw?: GraphNode;
  x?: number;
  y?: number;
  z?: number;
}
interface FGLink {
  source: string | FGNode;
  target: string | FGNode;
  label: string;
}


// Links were previously a flat 50%-opacity gray at 0.6px width -- barely
// visible against the graph background, and with no distance/charge/collision
// force actually applied (GRAPH_CONFIG declared them but nothing wired them
// up), the layout had no consistent link length or node spacing, so it read
// as a random tangle rather than a legible structure. Fully opaque, wider
// default links plus a bright highlight+particle treatment for whatever's
// connected to the selected node fixes both the "can't see the edges" and
// the "looks disorganized" complaints together.
const LINK_COLOR_DEFAULT = '#94a3b8'; // slate-400, fully opaque
const LINK_COLOR_DIM = '#334155'; // slate-700 -- unrelated links recede once something is selected
const LINK_COLOR_HIGHLIGHT = '#60a5fa'; // blue-400
const LINK_WIDTH_DEFAULT = 1.1;
const LINK_WIDTH_HIGHLIGHT = 3.2;

/**
 * The actual 3D force graph. Only ever loaded client-side (the parent wraps it
 * in next/dynamic with ssr:false) so Three.js never runs during SSR.
 */
export default function VulnGraph3DInner({ graph, onNodeClick, height = 460 }: Props) {
  const fgRef = useRef<ForceGraphMethods<NodeObject<FGNode>, LinkObject<FGNode, FGLink>> | undefined>(undefined);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const data = useMemo(() => prepareData(graph), [graph]);

  useEffect(() => {
    setSelectedId(null);
    const fg = fgRef.current;
    if (fg) {
      // frame the graph
      fg.cameraPosition({ z: CAMERA_DISTANCE });
      const t = setTimeout(() => fg.zoomToFit(200, 60), 600);
      return () => clearTimeout(t);
    }
    return undefined;
  }, [data]);

  // Wire up the link-distance/charge-repulsion/collision forces GRAPH_CONFIG
  // already declares -- react-force-graph only exposes alpha/velocity decay
  // and cooldown as direct props, so the rest of the d3-force simulation has
  // to be reached into via d3Force(). Without this the graph falls back to
  // the library's raw defaults, which pack same-sized nodes far too close
  // together for a graph with 4-14px node radii.
  useEffect(() => {
    const fg = fgRef.current;
    if (!fg) return undefined;
    const linkForce = fg.d3Force('link') as
      { distance?: (d: number) => void; strength?: (s: number) => void } | undefined;
    linkForce?.distance?.(GRAPH_CONFIG.linkDistance);
    linkForce?.strength?.(GRAPH_CONFIG.linkStrength);
    const chargeForce = fg.d3Force('charge') as { strength?: (s: number) => void } | undefined;
    chargeForce?.strength?.(GRAPH_CONFIG.chargeStrength);
    fg.d3Force('collide', forceCollide(GRAPH_CONFIG.collideRadius) as never);
    const t = setTimeout(() => fg.d3ReheatSimulation(), 0);
    return () => clearTimeout(t);
  }, [data]);

  // Default zoom/rotate speed feels twitchy for a graph you're trying to
  // read rather than a 3D game -- slow both down once OrbitControls mounts
  // (ForceGraph3D loads its Three.js internals asynchronously, so retry
  // until controls() actually returns something).
  useEffect(() => {
    const applyControls = () => {
      const controls = fgRef.current?.controls() as
        { zoomSpeed?: number; rotateSpeed?: number } | undefined;
      if (controls) {
        controls.zoomSpeed = 0.35;
        controls.rotateSpeed = 0.6;
        return true;
      }
      return false;
    };
    if (!applyControls()) {
      const t = setTimeout(applyControls, 500);
      return () => clearTimeout(t);
    }
    return undefined;
  }, [data]);

  if (!data.nodes.length) {
    return (
      <div className="flex items-center justify-center text-[var(--muted)] text-sm"
           style={{ height }}>
        No vulnerable dependencies to graph.
      </div>
    );
  }

  const linkEndpointId = (end: string | FGNode): string =>
    typeof end === 'string' ? end : end.id;
  const isLinkSelected = (l: FGLink): boolean =>
    !!selectedId && (linkEndpointId(l.source) === selectedId || linkEndpointId(l.target) === selectedId);

  return (
    <div style={{ height }} className="rounded-md border border-[var(--border-color)] bg-[var(--background)]/40 overflow-hidden">
      <ForceGraph3D
        ref={fgRef}
        graphData={data}
        nodeRelSize={GRAPH_CONFIG.nodeRelSize}
        cooldownTicks={GRAPH_CONFIG.cooldownTicks}
        d3AlphaDecay={GRAPH_CONFIG.d3AlphaDecay}
        d3VelocityDecay={GRAPH_CONFIG.d3VelocityDecay}
        linkDirectionalArrowLength={4}
        linkDirectionalArrowRelPos={1}
        linkLabel={(l: FGLink) => l.label}
        linkColor={(l: FGLink) => (
          isLinkSelected(l) ? LINK_COLOR_HIGHLIGHT : selectedId ? LINK_COLOR_DIM : LINK_COLOR_DEFAULT
        )}
        linkWidth={(l: FGLink) => (isLinkSelected(l) ? LINK_WIDTH_HIGHLIGHT : LINK_WIDTH_DEFAULT)}
        linkOpacity={0.9}
        linkDirectionalParticles={(l: FGLink) => (isLinkSelected(l) ? 4 : 0)}
        linkDirectionalParticleWidth={2.4}
        linkDirectionalParticleColor={() => LINK_COLOR_HIGHLIGHT}
        linkDirectionalParticleSpeed={0.006}
        nodeColor={nodeColor}
        nodeVal={nodeVal}
        nodeLabel={nodeLabel}
        nodeThreeObject={nodeThreeObject}
        nodeThreeObjectExtend
        onNodeClick={(n: FGNode) => {
          setSelectedId((prev) => (prev === n.id ? null : n.id));
          if (n.__raw) onNodeClick?.(n.__raw);
        }}
        onBackgroundClick={() => setSelectedId(null)}
        showNavInfo={false}
        backgroundColor="rgba(0,0,0,0)"
      />
    </div>
  );
}

// Hard backstop so a pathological report can't freeze the tab in WebGL.
// The shared capGraph drops the lowest-severity CVEs first, then the least
// important node types, and reports what it hid (the wrapper shows it).
function prepareData(graphIn: GraphData) {
  const { graph } = capGraph(graphIn, MAX_CVES_3D, HARD_NODE_CAP_3D);
  return {
    nodes: graph.nodes.map((n) => ({ ...n, __raw: n })) as FGNode[],
    links: graph.links.map((l) => ({ source: l.source, target: l.target, label: l.label })) as FGLink[],
  };
}

function isUnreached(n: GraphNode): boolean {
  return !!n.reachability && !!REACHABILITY_INFO[n.reachability]?.dim;
}

function baseColor(n: GraphNode): string {
  if (n.type === 'cve' || n.type === 'finding') {
    return SEVERITY_COLORS[(n.severity as Severity) || 'UNKNOWN'] || SEVERITY_COLORS.UNKNOWN;
  }
  if (n.type === 'package') {
    return PACKAGE_GROUP_COLORS[n.group || 'dependency'] || NODE_COLORS.package;
  }
  return NODE_COLORS[n.type] || '#94a3b8';
}

function nodeColor(node: FGNode): string {
  const n = node.__raw ?? (node as unknown as GraphNode);
  // Code that is never imported is drawn faded: same graph, less alarm.
  return isUnreached(n) ? DIM_COLOR : baseColor(n);
}

function nodeVal(node: FGNode): number {
  const n = node.__raw ?? (node as unknown as GraphNode);
  switch (n.type) {
    case 'cve': return cveNodeRadius(n.cvss_score, n.severity ?? 'UNKNOWN');
    case 'finding': return cveNodeRadius(null, n.severity ?? 'UNKNOWN');
    case 'package': return packageNodeRadius(n.cve_count);
    case 'cwe': return CWE_NODE_SIZE;
    case 'fix': return FIX_NODE_SIZE;
    case 'file': return FILE_NODE_SIZE;
    case 'site': return SITE_NODE_SIZE;
    case 'category': return CATEGORY_NODE_SIZE;
    case 'technology': return TECH_NODE_SIZE;
    default: return FILE_NODE_SIZE;
  }
}

function escapeHtml(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

// Hover tooltip (HTML): what the node is and what it means, not just its id.
export function nodeMeaning(n: GraphNode): string[] {
  const lines: string[] = [];
  const reach = n.reachability ? REACHABILITY_INFO[n.reachability]?.label : '';
  switch (n.type) {
    case 'cve':
      lines.push(`${n.severity || 'UNKNOWN'}${n.cvss_score != null ? ` · CVSS ${n.cvss_score.toFixed(1)}` : ''}`);
      if (reach) lines.push(reach);
      break;
    case 'package': {
      const traits = [n.group, n.direct === false ? 'transitive' : n.direct ? 'direct' : '', n.dev ? 'dev-only' : '']
        .filter(Boolean);
      if (n.cve_count) lines.push(`${n.cve_count} known vulnerabilit${n.cve_count === 1 ? 'y' : 'ies'}`);
      if (traits.length) lines.push(traits.join(' · '));
      if (reach) lines.push(reach);
      break;
    }
    case 'cwe':
      if (n.title) lines.push(n.title);
      break;
    case 'fix':
      lines.push('Upgrade that closes every advisory on this package');
      if (n.command) lines.push(n.command);
      break;
    case 'file':
      lines.push(n.kind === 'symbol' ? 'Calls the vulnerable function here'
        : n.kind === 'import' ? 'Imports the package here' : 'Uses the package here');
      break;
    case 'finding':
      lines.push(n.severity || 'UNKNOWN');
      break;
    default:
      break;
  }
  return lines;
}

function nodeLabel(node: FGNode): string {
  const n = node.__raw ?? (node as unknown as GraphNode);
  const details = nodeMeaning(n).map((l) => `<div>${escapeHtml(l)}</div>`).join('');
  return `<div style="max-width:320px"><b>${escapeHtml(n.label || '')}</b>${details}` +
    '<div style="opacity:.7;margin-top:2px">click for details</div></div>';
}

function nodeThreeObject(node: FGNode): SpriteText | null {
  const n = node.__raw ?? (node as unknown as GraphNode);
  // Only label the meaningful nodes; files are too numerous and clutter 3D.
  if (n.type === 'file') return null;
  const marker = n.reachability ? REACHABILITY_INFO[n.reachability]?.marker : '';
  const sprite = new SpriteText(`${marker ? `${marker} ` : ''}${n.label || ''}`);
  sprite.color = '#e2e8f0';
  // Same colour as the node itself (CVE/finding by severity, package by
  // client/server, faded when unreached).
  sprite.backgroundColor = nodeColor(node);
  sprite.padding = 2;
  sprite.textHeight = 4;
  // three ships untyped in this build, so the inherited Object3D.position isn't
  // visible on the SpriteText type — cast through unknown to nudge the label
  // above the node sphere. (Runtime: SpriteText is a THREE.Sprite, has position.)
  (sprite as unknown as { position: { y: number } }).position.y = 8;
  return sprite;
}
