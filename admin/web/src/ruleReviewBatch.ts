export interface BatchReviewResult {
  succeeded: number;
  failed: number;
  results: Array<{ id: number; ok: boolean; detail: string }>;
}

export function reviewableIds(rows: Array<{ id: number; member_id: number }>, selfId: number): number[] {
  const seen = new Set<number>();
  const ids: number[] = [];
  for (const row of rows) {
    if (row.member_id === selfId || seen.has(row.id)) continue;
    seen.add(row.id);
    ids.push(row.id);
  }
  return ids;
}

export function keptSelection(selected: number[], reviewable: number[]): number[] {
  const allowed = new Set(reviewable);
  return selected.filter((id) => allowed.has(id));
}

export function batchConfirmText(action: "approve" | "reject", count: number): string {
  const verb = action === "approve" ? "通过" : "驳回";
  return `确定${verb}选中的 ${count} 条？`;
}

export function batchOutcome(
  action: "approve" | "reject",
  result: BatchReviewResult,
): { level: "success" | "warning" | "error"; text: string } {
  const verb = action === "approve" ? "通过" : "驳回";
  if (result.failed === 0) return { level: "success", text: `已${verb} ${result.succeeded} 条` };
  const details = result.results
    .filter((item) => !item.ok)
    .map((item) => `${item.id}：${item.detail}`)
    .join("；");
  if (result.succeeded === 0) return { level: "error", text: details || `没有${verb}` };
  return { level: "warning", text: `已${verb} ${result.succeeded} 条，${result.failed} 条未处理：${details}` };
}
