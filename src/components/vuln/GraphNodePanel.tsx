'use client';

// Side panel for a clicked graph node: every node type says what it is and
// what it means, derived from the report itself (no extra requests).

import React from 'react';
import { CVEFinding, GraphNode, VulnReport } from './types';
import { WebFinding, WebVulnReport } from './webTypes';
import { REACHABILITY_INFO } from './config/colors';

export interface NodeAction {
  text: string;
  hint?: string;
  onClick?: () => void;
}

export interface NodeDetails {
  heading: string;
  kind: string;
  facts: string[];
  code?: string;
  link?: { href: string; text: string };
  items: NodeAction[];
}

const SEV_RANK: Record<string, number> = { CRITICAL: 0, HIGH: 1, MEDIUM: 2, LOW: 3, INFO: 4, UNKNOWN: 5 };

function cweUrl(id: string): string | undefined {
  const m = id.match(/CWE-(\d+)/i);
  return m ? `https://cwe.mitre.org/data/definitions/${m[1]}.html` : undefined;
}

function reach(r?: string | null): string {
  return r ? REACHABILITY_INFO[r]?.label || r : '';
}

function stripPrefix(id: string): string {
  return id.replace(/^[a-z]+:/, '');
}

export function describeDependencyNode(
  node: GraphNode, report: VulnReport, open: (f: CVEFinding) => void,
): NodeDetails {
  const all = report.all_findings || [];
  const bySev = (a: CVEFinding, b: CVEFinding) => (SEV_RANK[a.severity] ?? 9) - (SEV_RANK[b.severity] ?? 9);
  const cveItem = (f: CVEFinding): NodeAction => ({
    text: `${f.id} · ${f.severity}${f.cvss_score != null ? ` ${f.cvss_score.toFixed(1)}` : ''}`,
    hint: `${f.package_name}@${f.installed_version}${f.summary ? ` — ${f.summary}` : ''}`,
    onClick: () => open(f),
  });
  const pkgKey = (f: CVEFinding) => `${f.package_ecosystem}:${f.package_name}`;

  switch (node.type) {
    case 'cve': {
      const hits = all.filter((f) => f.id === node.label);
      const first = hits[0];
      return {
        heading: node.label,
        kind: 'Advisory',
        facts: [
          `${node.severity || first?.severity || 'UNKNOWN'}${node.cvss_score != null ? ` · CVSS ${node.cvss_score.toFixed(1)}` : ''}`,
          first?.summary || '',
          reach(node.reachability || first?.reachability),
          hits.length > 1 ? `Affects ${hits.length} packages — pick one for full details:` : '',
        ].filter(Boolean),
        items: hits.map((f) => ({
          text: `${f.package_name}@${f.installed_version}`,
          hint: f.fixed_version ? `fixed in ${f.fixed_version}` : 'no fix published',
          onClick: () => open(f),
        })),
      };
    }
    case 'package': {
      const key = stripPrefix(node.id);
      const hits = all.filter((f) => pkgKey(f) === key).sort(bySev);
      const files = new Set<string>();
      hits.forEach((f) => (f.usage_evidence?.length ? f.usage_evidence.map((e) => e.file) : f.usage_files || [])
        .forEach((p) => files.add(p)));
      const traits = [node.group, node.direct === false ? 'transitive (lockfile only)' : node.direct ? 'direct dependency' : '',
        node.dev ? 'dev-only' : ''].filter(Boolean);
      return {
        heading: node.label,
        kind: 'Package',
        facts: [
          traits.join(' · '),
          reach(node.reachability),
          files.size ? `Used in ${files.size} file${files.size === 1 ? '' : 's'}: ${Array.from(files).slice(0, 5).join(', ')}` : '',
          `${hits.length} known vulnerabilit${hits.length === 1 ? 'y' : 'ies'}:`,
        ].filter(Boolean),
        items: hits.map(cveItem),
      };
    }
    case 'cwe': {
      const hits = all.filter((f) => (f.cwe_ids || []).includes(node.label)).sort(bySev);
      const href = cweUrl(node.label);
      return {
        heading: node.label,
        kind: 'Weakness class',
        facts: [node.title || 'Weakness category from the CWE catalogue',
          `${hits.length} advisor${hits.length === 1 ? 'y' : 'ies'} in this report belong to it:`],
        link: href ? { href, text: 'Read on cwe.mitre.org' } : undefined,
        items: hits.map(cveItem),
      };
    }
    case 'fix': {
      // id is fix:<eco>:<name> (one fix per package); older reports used fix:<cve>.
      const key = stripPrefix(node.id);
      let hits = all.filter((f) => pkgKey(f) === key);
      if (!hits.length) hits = all.filter((f) => f.id === key);
      const command = node.command || hits.find((f) => f.upgrade_command)?.upgrade_command || '';
      const closes = hits.filter((f) => f.fixed_version);
      const open_ = hits.filter((f) => !f.fixed_version);
      return {
        heading: node.label,
        kind: 'Fix',
        facts: [
          'Lowest upgrade that closes every advisory with a published fix on this package.',
          open_.length ? `${open_.length} advisor${open_.length === 1 ? 'y has' : 'ies have'} no fix yet and stay open.` : '',
          `Closes ${closes.length}:`,
        ].filter(Boolean),
        code: command || undefined,
        items: closes.sort(bySev).map(cveItem),
      };
    }
    case 'file': {
      const path = stripPrefix(node.id);
      const lines: NodeAction[] = [];
      const pkgs = new Set<string>();
      for (const f of all) {
        const ev = (f.usage_evidence || []).filter((e) => e.file === path);
        if (ev.length || (f.usage_files || []).includes(path)) pkgs.add(`${f.package_name}@${f.installed_version}`);
        for (const e of ev) {
          const text = `line ${e.line}: ${e.code.trim()}`;
          if (!lines.some((l) => l.text === text)) {
            lines.push({ text, hint: `${e.kind}${e.symbol ? ` ${e.symbol}` : ''} · ${f.package_name}` });
          }
        }
      }
      return {
        heading: path,
        kind: 'Source file',
        facts: [
          node.kind === 'symbol' ? 'Calls a function an advisory names as vulnerable.'
            : node.kind === 'import' ? 'Imports the vulnerable package.' : 'Uses the vulnerable package.',
          pkgs.size ? `Packages: ${Array.from(pkgs).join(', ')}` : '',
        ].filter(Boolean),
        items: lines.slice(0, 20),
      };
    }
    default:
      return { heading: node.label, kind: node.type, facts: [], items: [] };
  }
}

export function describeWebNode(
  node: GraphNode, report: WebVulnReport, open: (f: WebFinding) => void,
): NodeDetails {
  const all = (report.all_findings || []).filter((f) => !f.ai_dismissed);
  const item = (f: WebFinding): NodeAction => ({
    text: `${f.severity} · ${f.title}`,
    hint: f.url || undefined,
    onClick: () => open(f),
  });
  const sorted = (xs: WebFinding[]) => xs.sort((a, b) => (SEV_RANK[a.severity] ?? 9) - (SEV_RANK[b.severity] ?? 9));
  switch (node.type) {
    case 'site':
      return {
        heading: node.label, kind: 'Website',
        facts: [`${report.pages_scanned} page(s) scanned · ${all.length} finding(s)`,
          report.detected_technologies?.length
            ? `Technologies: ${report.detected_technologies.map((t) => t.name).join(', ')}` : ''].filter(Boolean),
        items: sorted([...all]).slice(0, 15).map(item),
      };
    case 'technology': {
      const name = stripPrefix(node.id);
      const base = name.split('@')[0];
      const hits = all.filter((f) => f.technology && (f.technology === base || `${f.technology}@${f.technology_version}` === name));
      return {
        heading: node.label, kind: 'Detected technology',
        facts: [hits.length ? `${hits.length} known vulnerabilit${hits.length === 1 ? 'y' : 'ies'} for this version:`
          : 'No known vulnerability matched this version.'],
        items: sorted(hits).map(item),
      };
    }
    case 'category': {
      const cat = stripPrefix(node.id);
      return {
        heading: node.label, kind: 'Finding category',
        facts: [`${all.filter((f) => f.category === cat).length} finding(s):`],
        items: sorted(all.filter((f) => f.category === cat)).map(item),
      };
    }
    case 'cve':
    case 'finding': {
      const f = all.find((x) => x.id === stripPrefix(node.id));
      return {
        heading: f?.title || node.label, kind: node.type === 'cve' ? 'Advisory' : 'Finding',
        facts: [f ? `${f.severity}${f.cvss_score != null ? ` · CVSS ${f.cvss_score.toFixed(1)}` : ''}` : '',
          f?.url ? `At ${f.url}` : '', f?.remediation ? `Fix: ${f.remediation}` : ''].filter(Boolean),
        items: f ? [{ text: 'Open full details', onClick: () => open(f) }] : [],
      };
    }
    default:
      return { heading: node.label, kind: node.type, facts: [], items: [] };
  }
}

export default function GraphNodePanel({ details, onClose }: { details: NodeDetails | null; onClose: () => void }) {
  if (!details) return null;
  return (
    <div className="mt-2 rounded-md border border-[var(--border-color)] bg-[var(--card-bg)] p-3 text-sm">
      <div className="flex items-start gap-2">
        <div className="min-w-0">
          <div className="text-[10px] uppercase tracking-wide text-[var(--muted)]">{details.kind}</div>
          <div className="font-semibold break-all">{details.heading}</div>
        </div>
        <button type="button" onClick={onClose} aria-label="Close node details"
                className="ml-auto text-[var(--muted)] hover:text-[var(--foreground)] px-1">✕</button>
      </div>
      {details.facts.map((fact) => (
        <p key={fact} className="mt-1 text-[var(--foreground)]/90">{fact}</p>
      ))}
      {details.code && (
        <pre className="mt-2 p-2 rounded bg-[var(--background)] text-xs overflow-auto">{details.code}</pre>
      )}
      {details.link && (
        <a href={details.link.href} target="_blank" rel="noopener noreferrer"
           className="mt-1 inline-block text-xs text-[var(--accent-primary)] hover:underline">{details.link.text} ↗</a>
      )}
      {details.items.length > 0 && (
        <ul className="mt-2 space-y-1 max-h-60 overflow-auto">
          {details.items.map((it, i) => (
            <li key={`${it.text}-${i}`}>
              {it.onClick ? (
                <button type="button" onClick={it.onClick}
                        className="text-left w-full rounded px-2 py-1 hover:bg-[var(--background)]">
                  <span className="text-[var(--accent-primary)]">{it.text}</span>
                  {it.hint && <span className="block text-xs text-[var(--muted)] truncate">{it.hint}</span>}
                </button>
              ) : (
                <div className="px-2 py-1">
                  <code className="text-xs break-all">{it.text}</code>
                  {it.hint && <span className="block text-xs text-[var(--muted)]">{it.hint}</span>}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
