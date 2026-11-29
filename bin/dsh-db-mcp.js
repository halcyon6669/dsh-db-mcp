#!/usr/bin/env node
// npm bin entry. All logic lives in src/cli.js so the launcher and the bin
// share one implementation; this shim only gives npm an executable file and
// runs the CLI (src/cli.js does not self-start when it is imported).
import { main } from "../src/cli.js";

main().catch((error) => {
  process.stderr.write(`dsh-db-mcp: ${(error && error.message) || error}\n`);
  process.exit(1);
});
