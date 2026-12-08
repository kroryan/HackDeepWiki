import { NextRequest, NextResponse } from 'next/server';

// Proxy to the backend's POST /api/wiki/import: the raw bytes of an exported
// wiki file (Markdown, JSON, Obsidian zip, .hdwreader, MediaWiki XML, .zim).
// Read at request time so the portable app's dynamically-chosen backend port
// works.
const getBackendBaseUrl = () => process.env.SERVER_BASE_URL || 'http://localhost:8001';

export async function POST(req: NextRequest) {
  try {
    const query = req.nextUrl.searchParams.toString();
    const body = await req.arrayBuffer();
    const response = await fetch(
      `${getBackendBaseUrl()}/api/wiki/import${query ? `?${query}` : ''}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body,
      },
    );
    const data = await response.text();
    return new NextResponse(data, {
      status: response.status,
      headers: { 'Content-Type': response.headers.get('Content-Type') || 'application/json' },
    });
  } catch (error) {
    console.error('Error proxying POST /api/wiki/import:', error);
    return NextResponse.json({ error: 'Internal Server Error' }, { status: 500 });
  }
}
