import { NextRequest, NextResponse } from 'next/server';

const TARGET_SERVER_BASE_URL = process.env.SERVER_BASE_URL || 'http://localhost:8001';

// Engraphis embedded memory dashboard: availability + deep-linked URL for the
// requested workspace (per-wiki-release or the cross-release "evolution"
// one). The first backend call may lazily start the embedded server, so it
// can take a moment. force-dynamic: must re-read on every call.
export const dynamic = 'force-dynamic';

// The backend reports the dashboard on 127.0.0.1. In LAN/server mode (the
// launcher sets HACKDEEPWIKI_BROWSER_BACKEND_PORT, and binds the dashboard on
// the LAN too) a browser on another machine must load it from THIS host --
// its own 127.0.0.1 is a different computer. Same rule as
// /api/runtime/backend: use the hostname the browser used to reach us.
function browserHostname(request: NextRequest): string {
  if (!process.env.HACKDEEPWIKI_BROWSER_BACKEND_PORT) return '';
  const host = request.headers.get('x-forwarded-host') || request.headers.get('host') || '';
  try {
    return new URL(`http://${host.split(',')[0].trim()}`).hostname;
  } catch {
    return '';
  }
}

function rewriteLoopback(url: unknown, hostname: string): unknown {
  if (typeof url !== 'string' || !hostname) return url;
  try {
    const parsed = new URL(url);
    if (!['127.0.0.1', 'localhost', '[::1]'].includes(parsed.hostname)) return url;
    parsed.hostname = hostname;
    return parsed.toString();
  } catch {
    return url;
  }
}

export async function GET(request: NextRequest) {
  try {
    const search = request.nextUrl.search || '';
    const backendResponse = await fetch(
      `${TARGET_SERVER_BASE_URL}/api/engraphis/status${search}`,
      { cache: 'no-store' }
    );
    const text = await backendResponse.text();
    const hostname = browserHostname(request);
    let body = text;
    if (hostname && backendResponse.ok) {
      try {
        const data = JSON.parse(text);
        if (data && typeof data === 'object') {
          data.url = rewriteLoopback(data.url, hostname);
          data.dashboard_url = rewriteLoopback(data.dashboard_url, hostname);
          body = JSON.stringify(data);
        }
      } catch {
        /* not JSON: pass through unchanged */
      }
    }
    return new NextResponse(body, {
      status: backendResponse.status,
      headers: { 'Content-Type': 'application/json' },
    });
  } catch (error) {
    console.error('Error in /api/engraphis/status proxy:', error);
    return NextResponse.json(
      { detail: { code: 'proxy_error', message: String(error) } },
      { status: 500 }
    );
  }
}
