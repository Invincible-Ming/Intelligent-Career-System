import type { Row } from "./types";
export const duration = (ms?: number) =>
  ms === undefined
    ? ""
    : ms >= 60000
      ? `${Math.floor(ms / 60000)} 分 ${Math.floor(ms / 1000) % 60} 秒`
      : `${(ms / 1000).toFixed(1)} 秒`;
export const date = (s?: string | number) => {
  if (!s) return "";
  const d = new Date(typeof s === "number" ? s * 1000 : s);
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleString("zh-CN", {
    ...(sameYear ? {} : { year: "numeric" }),
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
};
export const statusName = (s: string) =>
  (
    ({
      ready: "可用",
      pending: "排队中",
      processing: "处理中",
      failed: "未完成",
      completed: "已完成",
      running: "进行中",
      empty: "暂未找到",
      interrupted: "已中断",
      paused: "待审核",
      active: "进行中",
      stopped: "已停止",
      cancelled: "已取消",
      queued: "排队中",
      ended: "已结束",
      success: "已完成",
      unverified: "未完成验收",
      needs_input: "待补充",
      needs_revision: "待完善",
      parsing: "解析中",
      ocr: "识别中",
      indexing: "索引中",
      settled: "已结算",
      released: "已释放",
    }) as Row
  )[s] || s;
export const reportOf = (r: Row) =>
  r.result?.current_report || r.result?.report || r.result || {};
export const titleOf = (r: Row) =>
  r.display_title ||
  r.title ||
  r.label ||
  reportOf(r).job_analysis?.job_title ||
  reportOf(r).job_title ||
  "求职分析";
