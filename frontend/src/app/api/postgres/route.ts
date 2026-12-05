// GET /api/postgres -> the API's GET /postgres (can tables be imported? the last import)

import { forward } from "@/lib/backend";
import { checkRead } from "@/lib/guard";

export async function GET(request: Request): Promise<Response> {
  return checkRead(request) ?? (await forward("/postgres", { signal: request.signal }));
}
