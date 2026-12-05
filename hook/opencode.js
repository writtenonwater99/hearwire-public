import { spawn } from "node:child_process";

const argv = /* HEARWIRE_ARGV */ [];

export default {
  id: "hearwire",
  setup(ctx) {
    const controller = new AbortController();
    const signal = controller.signal;
    async function listen() {
      for await (const event of ctx.event.subscribe({ types: ["session.text.ended"], signal })) {
        if (event.type !== "session.text.ended" || typeof event.data?.text !== "string") continue;
        // Project plugin instances can see events from multiple locations.
        if (event.location?.directory !== ctx.location.directory) continue;
        const child = spawn(argv[0], argv.slice(1), {
          stdio: ["pipe", "ignore", "ignore"], windowsHide: true, shell: false,
        });
        child.on("error", () => {});
        child.stdin.on("error", () => {});
        child.stdin.end(JSON.stringify({
          text: event.data.text.slice(0, 16384), cwd: ctx.location.directory, session_id: event.data.sessionID,
        }));
        // Keep the child referenced so graceful shutdown lets it finish forwarding the reply.
      }
    }
    void listen().catch(() => {});
    return () => controller.abort();
  },
};
