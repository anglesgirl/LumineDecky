const MAX_BODY = 65536;
export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "GET" && url.pathname === "/ready") return new Response("ok");
    if (req.method !== "POST" || url.pathname !== "/v1/diag")
      return new Response("not found", { status: 404 });
    if (req.headers.get("x-diag-key") !== env.DIAG_KEY)
      return new Response("unauthorized", { status: 401 });
    const text = await req.text();
    if (text.length > MAX_BODY) return new Response("too large", { status: 413 });
    let data;
    try { data = JSON.parse(text); } catch { return new Response("bad json", { status: 400 }); }
    const now = new Date().toISOString();
    const id = now.replace(/[:.]/g, "-") + "-" + Math.random().toString(36).slice(2,10);
    const record = {
      id, received_at: now,
      app: String(data.app || "unknown").slice(0, 64),
      version: String(data.version || "").slice(0, 32),
      message: String(data.message || "").slice(0, 60000),
    };
    await env.DIAG_KV.put("diag:" + id, JSON.stringify(record), { expirationTtl: 60 * 60 * 24 * 90 });
    await env.DIAG_KV.put("latest", id);
    return Response.json({ ok: true, id });
  },
};
