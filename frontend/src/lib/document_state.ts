import type { Row } from "./types";
import { statusName } from "./format";
const pending = new Set([
  "pending",
  "queued",
  "processing",
  "parsing",
  "ocr",
  "indexing",
  "embedding",
  "retrying",
]);
export function documentState(doc: Row) {
  const stage = doc.processing_stage;
  if (doc.status === "failed" || stage === "failed")
    return {
      status: "failed",
      pending: false,
      label: doc.status === "ready" ? "索引失败" : "解析失败",
    };
  if (doc.status === "ready") {
    if (pending.has(stage))
      return {
        status: "processing",
        pending: true,
        label:
          stage === "indexing" || stage === "embedding"
            ? "索引构建中"
            : "等待构建索引",
      };
    return {
      status: "ready",
      pending: false,
      label: doc.document_type === "knowledge" ? "检索就绪" : "解析完成",
    };
  }
  return {
    status: doc.status,
    pending: pending.has(doc.status),
    label: statusName(stage && stage !== "completed" ? stage : doc.status),
  };
}
