// Serves the latest Kairos paper-mode snapshot from the public read-only Gist.
// Vercel's CDN caches the response, so browsers never call GitHub directly and
// GitHub's unauthenticated rate limit is not a concern.
const GIST_ID = "627168659590f86c1a735348680b996b";
const FILE = "kairos-snapshot.json";

export default async function handler(req, res) {
  res.setHeader("Cache-Control", "public, s-maxage=15, stale-while-revalidate=30");
  res.setHeader("Vercel-CDN-Cache-Control", "public, s-maxage=15, stale-while-revalidate=30");
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  try {
    const r = await fetch("https://api.github.com/gists/" + GIST_ID, {
      headers: { Accept: "application/vnd.github+json", "User-Agent": "kairos-dashboard" },
    });
    if (!r.ok) throw new Error("gist " + r.status);
    const gist = await r.json();
    const file = gist.files && gist.files[FILE];
    if (!file) throw new Error("file missing");
    let text = file.content;
    if (file.truncated && file.raw_url) {
      const raw = await fetch(file.raw_url);
      if (!raw.ok) throw new Error("raw " + raw.status);
      text = await raw.text();
    }
    const data = JSON.parse(text);
    res.setHeader("X-Kairos-Source", "gist");
    return res.status(200).send(JSON.stringify(data));
  } catch (err) {
    res.setHeader("Cache-Control", "no-store");
    return res.status(502).json({ error: "Snapshot unavailable" });
  }
}
