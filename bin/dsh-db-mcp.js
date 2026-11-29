#!/usr/bin/env node
// npm bin entry. All logic lives in src/cli.js so the launcher and the bin
// share one implementation; this shim only gives npm an executable file.
import "../src/cli.js";
