// POST /api/postgres/import -> the API's POST /postgres/import (import or refresh the snapshots)

import { forward } from "@/lib/backend";
import { checkWrite } from "@/lib/guard";

export async function POST(request: Request): Promise<Response> {
  // No body: the API reads which tables to import from its own settings, never
  // from a request. An import can take up to 4 minutes, within the 5 minutes
  // that fetch() waits for the API's answer.
  return (
    checkWrite(request) ??
    (await forward("/postgres/import", { method: "POST", signal: request.signal }))
  );
}
