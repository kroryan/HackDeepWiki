'use client';

import React, { Component, ReactNode, useEffect, useMemo, useState } from 'react';
import dynamic from 'next/dynamic';
import { FaCompress, FaExpand } from 'react-icons/fa';
import { GraphData, GraphNode } from './types';
import VulnGraph2D, { MAX_CVE_NODES_2D, HARD_NODE_CAP_2D } from './VulnGraph2D';
import { capGraph, hiddenSummary, MAX_CVES_3D, HARD_NODE_CAP_3D } from './config/cap';
import { NODE_COLORS, PACKAGE_GROUP_COLORS, SEVERITY_COLORS, DIM_COLOR } from './config/colors';

interface Props {
  graph: GraphData;
  onNodeClick?: (node: GraphNode) => void;
  height?: number | string;
}

// Load the Three.js graph client-side only (never during SSR).
const VulnGraph3DInner = dynamic(
  () => import('./VulnGraph3DInner'),
  {
    ssr: false,
    loading: () => (
      <div className="flex items-center justify-center text-[var(--muted)] text-sm h-full">
        Loading 3D graph…
      </div>
    ),
  },
);

type Mode = '3d' | '2d';

export default function VulnGraph3D({ graph, onNodeClick, height = 460 }: Props) {
  const [mode, setMode] = useState<Mode>('3d');
  const [isMaximized, setIsMaximized] = useState(false);

  // Esc exits fullscreen -- matches the convention of every other fullscreen
  // viewer in the app (Mermaid's diagram modal, the code reader, etc.).
  useEffect(() => {
    if (!isMaximized) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setIsMaximized(false);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isMaximized]);

  const effectiveHeight = isMaximized ? '100%' : height;
  // Same budgets as the views use, so the notice says exactly what is hidden.
  const truncation = useMemo(
    () => hiddenSummary(mode === '3d' ? capGraph(graph, MAX_CVES_3D, HARD_NODE_CAP_3D) : capGraph(graph, MAX_CVE_NODES_2D, HARD_NODE_CAP_2D)),
    [graph, mode],
  );
  const types = useMemo(() => new Set((graph?.nodes ?? []).map((n) => n.type)), [graph]);

  const toolbar = (
    <div className="flex items-center gap-2 mb-2">
      <div className="inline-flex rounded-md border border-[var(--border-color)] overflow-hidden text-xs">
        <button
          type="button"
          onClick={() => setMode('3d')}
          className={`px-3 py-1 ${mode === '3d' ? 'bg-[var(--accent-primary)] text-white' : 'text-[var(--muted)] hover:bg-[var(--background)]'}`}
        >
          3D
        </button>
        <button
          type="button"
          onClick={() => setMode('2d')}
          className={`px-3 py-1 ${mode === '2d' ? 'bg-[var(--accent-primary)] text-white' : 'text-[var(--muted)] hover:bg-[var(--background)]'}`}
        >
          2D (Mermaid)
        </button>
      </div>
      <span className="text-[11px] text-[var(--muted)]">
        {mode === '3d'
          ? 'click any node for what it means · drag to rotate · scroll to zoom'
          : 'click any node for what it means'}
      </span>
      <button
        type="button"
        onClick={() => setIsMaximized((m) => !m)}
        title={isMaximized ? 'Exit fullscreen (Esc)' : 'Fullscreen'}
        aria-label={isMaximized ? 'Exit fullscreen' : 'Fullscreen'}
        className="ml-auto flex items-center gap-1.5 px-2.5 py-1 text-xs rounded-md border border-[var(--border-color)] text-[var(--muted)] hover:text-[var(--accent-primary)] hover:border-[var(--accent-primary)] transition-colors"
      >
        {isMaximized ? <FaCompress /> : <FaExpand />}
        {isMaximized ? 'Exit fullscreen' : 'Fullscreen'}
      </button>
    </div>
  );

  const graphArea = (
    <div className={isMaximized ? 'flex-1 min-h-0' : ''}>
      {mode === '3d' ? (
        <ErrorBoundaryFallback onFallBack={() => setMode('2d')} height={effectiveHeight}>
          <VulnGraph3DInner graph={graph} onNodeClick={onNodeClick} height={effectiveHeight} />
        </ErrorBoundaryFallback>
      ) : (
        <VulnGraph2D graph={graph} height={effectiveHeight} onNodeClick={onNodeClick} />
      )}
      <Legend types={types} />
      {truncation && <p className="mt-1 text-[11px] text-amber-500">{truncation}</p>}
    </div>
  );

  if (isMaximized) {
    return (
      <div className="fixed inset-0 z-[100] bg-[var(--background)] p-4 flex flex-col">
        {toolbar}
        {graphArea}
      </div>
    );
  }

  return (
    <div>
      {toolbar}
      {graphArea}
    </div>
  );
}

// --- Legend: only the entries this graph actually contains ---

function Swatch({ color, label, dashed }: { color: string; label: string; dashed?: boolean }) {
  return (
    <span className="inline-flex items-center gap-1">
      <span className="inline-block w-2.5 h-2.5 rounded-full"
            style={{ background: color, outline: dashed ? '1px dashed #94a3b8' : undefined }} />
      {label}
    </span>
  );
}

function Legend({ types }: { types: Set<string> }) {
  const has = (t: string) => types.has(t);
  return (
    <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-[var(--muted)]">
      {(has('cve') || has('finding')) && (
        <>
          <Swatch color={SEVERITY_COLORS.CRITICAL} label="critical" />
          <Swatch color={SEVERITY_COLORS.HIGH} label="high" />
          <Swatch color={SEVERITY_COLORS.MEDIUM} label="medium" />
          <Swatch color={SEVERITY_COLORS.LOW} label="low" />
        </>
      )}
      {has('package') && (
        <>
          <Swatch color={PACKAGE_GROUP_COLORS.client} label="package · client (browser)" />
          <Swatch color={PACKAGE_GROUP_COLORS.server} label="package · server" />
          <Swatch color={DIM_COLOR} label="◌ not imported (lower risk)" dashed />
          <span>⚡ calls the vulnerable code</span>
        </>
      )}
      {has('cwe') && <Swatch color={NODE_COLORS.cwe || '#a855f7'} label="weakness (CWE)" />}
      {has('fix') && <Swatch color={NODE_COLORS.fix || '#22c55e'} label="fix (upgrade)" />}
      {has('file') && <Swatch color={NODE_COLORS.file || '#94a3b8'} label="source file using it" />}
      {has('site') && <Swatch color={NODE_COLORS.site || '#e2e8f0'} label="site" />}
      {has('technology') && <Swatch color={NODE_COLORS.technology || '#3b82f6'} label="technology" />}
      {has('category') && <Swatch color={NODE_COLORS.category || '#a855f7'} label="category" />}
    </div>
  );
}

// --- Error boundary: if Three.js blows up at runtime, drop to the 2D view ---

interface EBProps {
  children: ReactNode;
  onFallBack: () => void;
  height: number | string;
}
interface EBState {
  hasError: boolean;
}

class ErrorBoundaryFallback extends Component<EBProps, EBState> {
  state: EBState = { hasError: false };

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidCatch(error: unknown) {
    console.warn('3D vuln graph failed, falling back to 2D:', error);
    this.props.onFallBack();
  }

  render() {
    if (this.state.hasError) {
      return (
        <div className="flex items-center justify-center text-[var(--muted)] text-sm"
             style={{ height: this.props.height }}>
          3D graph unavailable — switching to 2D…
        </div>
      );
    }
    return this.props.children;
  }
}