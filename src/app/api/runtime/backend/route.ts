import { NextRequest, NextResponse } from 'next/server';

export const dynamic = 'force-dynamic';

export async function GET(request: NextRequest) {
  // SERVER_BASE_URL is injected by the standalone launcher after it chooses
  // a free backend port. Returning it from a server route avoids baking
  // localhost:8001 into browser bundles at `next build` time.
  //
  // Server/LAN mode (launcher --host 0.0.0.0): SERVER_BASE_URL stays the
  // loopback address the Next.js server itself uses, but a browser on
  // another machine must reach the backend on THIS host -- its own
  // 127.0.0.1 is a different computer. Build the URL from the hostname the
  // browser used to reach us, on the backend's port.
  const browserPort = process.env.HACKDEEPWIKI_BROWSER_BACKEND_PORT;
  if (browserPort && /^\d+$/.test(browserPort)) {
    const host = request.headers.get('x-forwarded-host') || request.headers.get('host') || '';
    let hostname = '';
    try {
      hostname = new URL(`http://${host.split(',')[0].trim()}`).hostname;
    } catch {
      hostname = '';
    }
    if (hostname) {
      const proto = (request.headers.get('x-forwarded-proto') || 'http').split(',')[0].trim() === 'https' ? 'https' : 'http';
      const h = hostname.includes(':') && !hostname.startsWith('[') ? `[${hostname}]` : hostname;
      return NextResponse.json({ baseUrl: `${proto}://${h}:${browserPort}` });
    }
  }
  return NextResponse.json({
    baseUrl: process.env.SERVER_BASE_URL || 'http://localhost:8001',
  });
}
