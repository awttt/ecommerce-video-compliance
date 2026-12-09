import assert from "node:assert/strict";
import test from "node:test";
import { batchConfirmText, batchOutcome, keptSelection, reviewableIds } from "./src/ruleReviewBatch.ts";

test("own submissions stay unchecked and duplicates are dropped", () => {
  assert.deepEqual(
    reviewableIds(
      [
        { id: 1, member_id: 7 },
        { id: 2, member_id: 8 },
        { id: 2, member_id: 8 },
        { id: 3, member_id: 9 },
      ],
      8,
    ),
    [1, 3],
  );
});

test("selection drops rows that are no longer reviewable", () => {
  assert.deepEqual(keptSelection([1, 2, 3], [3, 1]), [1, 3]);
  assert.deepEqual(keptSelection([], [1]), []);
});

test("confirm text names the count", () => {
  assert.equal(batchConfirmText("approve", 3), "确定通过选中的 3 条？");
  assert.equal(batchConfirmText("reject", 1), "确定驳回选中的 1 条？");
});

test("result text separates full success, partial failure and total failure", () => {
  assert.deepEqual(batchOutcome("approve", { succeeded: 2, failed: 0, results: [] }), {
    level: "success",
    text: "已通过 2 条",
  });
  assert.deepEqual(
    batchOutcome("reject", {
      succeeded: 1,
      failed: 2,
      results: [
        { id: 4, ok: true, detail: "" },
        { id: 9, ok: false, detail: "提交不存在" },
        { id: 5, ok: false, detail: "这条已经审过了" },
      ],
    }),
    { level: "warning", text: "已驳回 1 条，2 条未处理：9：提交不存在；5：这条已经审过了" },
  );
  assert.equal(
    batchOutcome("approve", {
      succeeded: 0,
      failed: 1,
      results: [{ id: 8, ok: false, detail: "不能审批自己提交的规则" }],
    }).level,
    "error",
  );
});
