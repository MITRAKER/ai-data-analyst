// DELETE /api/postgres/snapshots -> the API's DELETE /postgres/snapshots (remove every snapshot)

import { forward } from "@/lib/backend";
import { checkWrite } from "@/lib/guard";

export async function DELETE(request: Request): Promise<Response> {
  return (
    checkWrite(request) ??
    (await forward("/postgres/snapshots", { method: "DELETE", signal: request.signal }))
  );
}
