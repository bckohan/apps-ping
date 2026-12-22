interface Env {
  GITHUB_TOKEN: string;
  GITHUB_REPO: string;
  GITHUB_WORKFLOW: string;
  GITHUB_REF: string;
  NTFY_TOPIC: string;
}

// Checked from Cloudflare before each run, so a failure seen only from GitHub's
// runners can be told apart from APPS being unreachable.
const PROBE_URL = "https://apps.jpl.nasa.gov/";
const PROBE_TIMEOUT_MS = 10_000;

interface Probe {
  cf_probe: string; // ok, http_<code>, timeout or error
  cf_ms: string;
}

// Never throws: the workflow is started whatever the result.
async function probe(): Promise<Probe> {
  const start = Date.now();
  try {
    const resp = await fetch(PROBE_URL, {
      method: "HEAD",
      redirect: "manual", // any answer, a redirect too, means APPS is up
      headers: { "User-Agent": "apps-ping-dispatcher" },
      signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
    await resp.body?.cancel();
    const ms = String(Date.now() - start);
    return {
      cf_probe: resp.status < 500 ? "ok" : `http_${resp.status}`,
      cf_ms: ms,
    };
  } catch (err) {
    const name = err instanceof Error ? err.name : "";
    const timedOut = name === "TimeoutError" || name === "AbortError";
    console.warn(`APPS check from Cloudflare failed: ${err}`);
    return {
      cf_probe: timedOut ? "timeout" : "error",
      cf_ms: String(Date.now() - start),
    };
  }
}

async function dispatch(env: Env, inputs: Probe): Promise<void> {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${env.GITHUB_WORKFLOW}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "apps-ping-dispatcher",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: env.GITHUB_REF, inputs }),
  });
  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`GitHub returned ${resp.status}: ${body.slice(0, 300)}`);
  }
}

async function notify(env: Env, message: string): Promise<void> {
  try {
    await fetch(`https://ntfy.sh/${env.NTFY_TOPIC}`, {
      method: "POST",
      headers: {
        Title: "APPS ping dispatcher failed",
        Tags: "satellite,warning",
        Priority: "high",
        Click: `https://github.com/${env.GITHUB_REPO}/actions`,
      },
      body: message,
    });
  } catch (err) {
    console.error("ntfy notification failed", err);
  }
}

export default {
  async scheduled(_controller, env, _ctx): Promise<void> {
    try {
      const inputs = await probe();
      await dispatch(env, inputs);
      console.log(
        `Dispatched ${env.GITHUB_WORKFLOW} on ${env.GITHUB_REPO} (APPS from Cloudflare: ${inputs.cf_probe} in ${inputs.cf_ms} ms)`,
      );
    } catch (err) {
      const message = `Could not start the apps-ping workflow, so APPS is not being checked. ${err}`;
      console.error(message);
      await notify(env, message);
      throw err; // mark the invocation as failed in the Workers logs
    }
  },
} satisfies ExportedHandler<Env>;
