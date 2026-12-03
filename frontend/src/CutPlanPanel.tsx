import { Alert, Button, Empty, InputNumber, Popconfirm, Tabs, Tag, Tooltip, Typography } from "antd";
import type { ComponentProps } from "react";

import { MaskPanel } from "./MaskPanel";
import type { Coverage, CutSpan, Mask, Unlocated } from "./types";

const { Text } = Typography;

/** 行内时间：m:ss，秒保留一位小数。 */
export function formatSec(value: number): string {
  const total = Math.round(Math.max(0, value) * 10) / 10;
  const minutes = Math.floor(total / 60);
  const rest = total - minutes * 60;
  return `${minutes}:${rest.toFixed(1).padStart(4, "0")}`;
}

/** 汇总时长：mm:ss。 */
function formatSpan(sec: number): string {
  const safe = Math.max(0, sec);
  return `${Math.floor(safe / 60)}:${String(Math.floor(safe % 60)).padStart(2, "0")}`;
}

/** 边界不是按静音切开的，就需要人工确认。 */
function edgeNeedsCheck(method?: string): boolean {
  return method != null && method !== "" && method !== "silence";
}

export function CutPlanPanel(props: {
  cuts: CutSpan[];
  masks: Mask[];
  unlocated: Unlocated[];
  coverage?: readonly Coverage[];
  duration: number;
  margin: number;
  onMargin: (value: number) => void;
  onRemoveCut: (index: number) => void;
  onSeek: (sec: number, play: boolean) => void;
  maskProps: ComponentProps<typeof MaskPanel>;
}): JSX.Element {
  const { cuts, masks, coverage, margin, onMargin, onRemoveCut, onSeek, maskProps } = props;
  const totalSec = cuts.reduce((sum, cut) => sum + Math.max(0, cut.end_sec - cut.start_sec), 0);
  const uncovered = (coverage ?? []).filter((item) => item.status === "uncovered");

  const cutList =
    cuts.length === 0 ? (
      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有需要删除的口播句子" />
    ) : (
      <>
        <div style={{ padding: "6px 8px" }}>
          <Text type="secondary">
            删除 {cuts.length} 段 · 共 {formatSpan(totalSec)}
          </Text>
        </div>
        {cuts.map((cut, index) => {
          const text = cut.unit_text?.trim() || "（没有整句原文）";
          const triggers = cut.triggers ?? [];
          return (
            <div className="cut-plan-row" key={`${cut.start_sec}-${cut.end_sec}-${index}`}>
              <span className="cut-plan-time">
                {formatSec(cut.start_sec)} – {formatSec(cut.end_sec)}
              </span>
              <Tooltip title={text}>
                <span className="cut-plan-text">{text}</span>
              </Tooltip>
              {triggers.slice(0, 3).map((trigger, triggerIndex) => (
                <Tag key={`${trigger}-${triggerIndex}`} style={{ marginInlineEnd: 0 }}>
                  {trigger}
                </Tag>
              ))}
              {triggers.length > 3 ? <Tag style={{ marginInlineEnd: 0 }}>+{triggers.length - 3}</Tag> : null}
              {edgeNeedsCheck(cut.method_start) || edgeNeedsCheck(cut.method_end) ? (
                <Tag color="orange" style={{ marginInlineEnd: 0 }}>
                  边界需确认
                </Tag>
              ) : null}
              <Button size="small" onClick={() => onSeek(Math.max(0, cut.start_sec - 1), true)}>
                听一下
              </Button>
              <Popconfirm
                title="这段就不再删除了？"
                okText="恢复"
                cancelText="取消"
                onConfirm={() => onRemoveCut(index)}
              >
                <Button size="small">恢复</Button>
              </Popconfirm>
            </div>
          );
        })}
      </>
    );

  const maskBody = (
    <div>
      <div className="mask-panel-bar">
        <span>遮挡余量</span>
        <InputNumber
          size="small"
          min={0}
          max={0.5}
          step={0.05}
          value={margin}
          onChange={(value) => onMargin(Number(value) || 0)}
        />
        <Text type="secondary" style={{ fontSize: 12 }}>
          超出删除段前后，各多盖这么久
        </Text>
      </div>
      <MaskPanel {...maskProps} />
    </div>
  );

  return (
    <>
      {uncovered.length > 0 ? (
        <Alert
          type="warning"
          showIcon
          message={`${uncovered.length} 处违规点还没有遮盖，导出时会被拦住`}
          description={
            <ul style={{ margin: 0, paddingInlineStart: 18 }}>
              {uncovered.map((item, index) => (
                <li key={item.finding_id || `${item.text}-${item.start_sec}-${index}`}>
                  <button
                    type="button"
                    className="mask-link"
                    onClick={() => onSeek(item.start_sec, false)}
                  >
                    {item.text || "未命名命中"}（{formatSec(item.start_sec)}）
                  </button>
                  {item.reason && <span> · {item.reason}</span>}
                </li>
              ))}
            </ul>
          }
        />
      ) : null}
      <Tabs
        className="cut-plan"
        size="small"
        items={[
          { key: "cuts", label: `删除（${cuts.length} 段）`, children: cutList },
          { key: "masks", label: `遮挡（${masks.length} 处）`, children: maskBody },
        ]}
      />
    </>
  );
}
