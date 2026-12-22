// Lints the TypeScript source with n8n's own rules. n8n's scan does this only after publishing, from the
// attested commit; a local scan checks the built package, where most of these rules do nothing.
import { lintDirectory, SOURCE_FILE_PATTERNS } from "../../node_modules/@n8n/scan-community-package/dist/scanner.js";

const result = await lintDirectory(import.meta.dirname, SOURCE_FILE_PATTERNS);
console.log(result.passed ? "n8n source scan passed" : `${result.message}\n${result.details ?? ""}`);
process.exitCode = result.passed ? 0 : 1;
