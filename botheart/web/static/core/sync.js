/**
 * BotHeart 轻量多端状态同步客户端（SSE /api/sync/events）。
 * - 使用 fetch 流式读取并走 Authorization 请求头，绝不将令牌放进 URL；
 * - 页面不可见时暂停连接，恢复可见或身份变更时自动重建；
 * - 指数退避重连（1s -> 2s -> 4s -> 8s -> 15s），不制造风暴。
 */

/**
 * @param {object} opts
 * @param {(path: string, init?: RequestInit) => Promise<Response>} [opts.fetchStream]
 * @param {(ev: {type: string, resource: string, revision: number, updated_at: number, actor?: string}) => void} opts.onEvent
 * @param {(state: "connected" | "reconnecting" | "paused" | "offline") => void} [opts.onState]
 */
export function createSyncClient({ fetchStream, onEvent, onState }) {
  let active = false;
  let controller = null;
  let retryTimer = null;
  let backoffMs = 1000;

  function setState(st) {
    if (typeof onState === "function") {
      try { onState(st); } catch (_) {}
    }
  }

  function clearRetry() {
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
  }

  function abortCurrent() {
    if (controller) {
      try { controller.abort(); } catch (_) {}
      controller = null;
    }
  }

  function scheduleReconnect() {
    clearRetry();
    if (!active || document.hidden) {
      setState("paused");
      return;
    }
    setState("reconnecting");
    const delay = backoffMs;
    backoffMs = Math.min(15000, backoffMs * 2);
    retryTimer = setTimeout(() => {
      retryTimer = null;
      if (active && !document.hidden) connect();
    }, delay);
  }

  async function connect() {
    clearRetry();
    abortCurrent();
    if (!active || document.hidden) {
      setState("paused");
      return;
    }

    const ctrl = new AbortController();
    controller = ctrl;
    const headers = { Accept: "text/event-stream" };

    try {
      const resp = typeof fetchStream === "function"
        ? await fetchStream("/api/sync/events", {
            method: "GET",
            headers,
            cache: "no-store",
            signal: ctrl.signal,
          })
        : await fetch("/api/sync/events", {
            method: "GET",
            headers,
            cache: "no-store",
            credentials: "same-origin",
            signal: ctrl.signal,
          });
      if (!resp.ok || !resp.body) {
        if (resp.status === 401 || resp.status === 403) {
          setState("offline");
          return;
        }
        scheduleReconnect();
        return;
      }

      setState("connected");

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let eventName = "message";
      let dataLines = [];

      while (active && controller === ctrl) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buffer.indexOf("\n")) >= 0) {
          const line = buffer.slice(0, idx).replace(/\r$/, "");
          buffer = buffer.slice(idx + 1);
          if (!line) {
            if (dataLines.length) {
              const raw = dataLines.join("\n");
              const evType = eventName;
              dataLines = [];
              eventName = "message";
              if (evType === "ready") {
                backoffMs = 1000;
              } else if (evType === "resource.changed") {
                try {
                  const parsed = JSON.parse(raw);
                  if (parsed && typeof onEvent === "function") onEvent(parsed);
                } catch (_) {}
              }
            } else {
              eventName = "message";
            }
          } else if (line.startsWith(":")) {
            continue;
          } else if (line.startsWith("event:")) {
            eventName = line.slice(6).trim();
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trim());
          }
        }
      }
      if (active && controller === ctrl) scheduleReconnect();
    } catch (err) {
      if (ctrl.signal.aborted || !active) return;
      scheduleReconnect();
    }
  }

  function onVisChange() {
    if (!active) return;
    if (document.hidden) {
      clearRetry();
      abortCurrent();
      setState("paused");
    } else {
      backoffMs = 1000;
      connect();
    }
  }

  return {
    start() {
      if (active) return;
      active = true;
      document.addEventListener("visibilitychange", onVisChange);
      if (!document.hidden) connect();
      else setState("paused");
    },
    restart() {
      backoffMs = 1000;
      clearRetry();
      abortCurrent();
      if (active && !document.hidden) connect();
    },
    stop() {
      active = false;
      clearRetry();
      abortCurrent();
      document.removeEventListener("visibilitychange", onVisChange);
      setState("offline");
    },
  };
}
