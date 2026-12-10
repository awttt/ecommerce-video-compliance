import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";

import {
  FILTER_ALL,
  SPEECH_SOURCE,
  canonicalCategory,
  categoryCounts,
  displayTimeRange,
  filterFindings,
  findingKey,
  findingsEmptyText,
  lastMatchingRow,
  splitFindingsBySource,
} from "./findingsView";
import { CATEGORY_COLOR, type Finding } from "./types";

export interface FindingsTableHandle {
  reveal: (finding: Finding) => void;
}

interface FindingsTableProps {
  jobId: string;
  findings: readonly Finding[];
  running: boolean;
  activeKey: string;
  onOpen: (finding: Finding) => void;
}

function columnEmptyText(running: boolean, kind: "speech" | "picture"): string {
  if (running) return findingsEmptyText(true, "");
  return kind === "speech" ? "没有口播命中" : "没有画面文字";
}

function FindingCard({
  finding,
  active,
  onOpen,
}: {
  finding: Finding;
  active: boolean;
  onOpen: (finding: Finding) => void;
}) {
  return (
    <button
      type="button"
      className={active ? "finding-card finding-card-active" : "finding-card"}
      data-row-key={findingKey(finding)}
      onClick={() => onOpen(finding)}
    >
      <span className="finding-card-time">{displayTimeRange(finding.时间点)}</span>
      <span className="finding-card-text">{finding.原文 || "—"}</span>
    </button>
  );
}

function FindingColumn({
  title,
  kind,
  findings,
  filter,
  running,
  activeKey,
  onOpen,
  onFilter,
}: {
  title: string;
  kind: "speech" | "picture";
  findings: readonly Finding[];
  filter: string;
  running: boolean;
  activeKey: string;
  onOpen: (finding: Finding) => void;
  onFilter: (category: string) => void;
}) {
  const visible = filterFindings(findings, filter);
  const tags = categoryCounts(findings);
  return (
    <section className="findings-column" aria-label={title}>
      <div className="findings-column-head">
        <h3 className="findings-column-title">{title}</h3>
        {tags.length > 0 ? (
          <div className="findings-filters">
            {tags.map((tag) => {
              const selected = canonicalCategory(filter) === tag.category;
              return (
                <button
                  key={tag.category}
                  type="button"
                  className={selected ? "finding-filter is-active" : "finding-filter"}
                  aria-pressed={selected}
                  onClick={() => onFilter(selected ? FILTER_ALL : tag.category)}
                >
                  <i style={{ background: CATEGORY_COLOR[tag.category] || "#8b968f" }} />
                  {tag.category}
                  <span className="finding-filter-count">{tag.count}</span>
                </button>
              );
            })}
          </div>
        ) : null}
      </div>
      {visible.length === 0 ? (
        <div className="findings-empty">
          {filter !== FILTER_ALL ? findingsEmptyText(false, filter) : columnEmptyText(running, kind)}
        </div>
      ) : (
        <div className="findings-column-list">
          {visible.map((finding) => (
            <FindingCard
              key={findingKey(finding)}
              finding={finding}
              active={findingKey(finding) === activeKey}
              onOpen={onOpen}
            />
          ))}
        </div>
      )}
    </section>
  );
}

export const FindingsTable = forwardRef<FindingsTableHandle, FindingsTableProps>(function FindingsTable(
  { jobId, findings, running, activeKey, onOpen },
  ref,
) {
  const [trackedJobId, setTrackedJobId] = useState(jobId);
  const [scrollRequest, setScrollRequest] = useState<{ key: string; nonce: number } | null>(null);
  const [speechFilter, setSpeechFilter] = useState(FILTER_ALL);
  const [pictureFilter, setPictureFilter] = useState(FILTER_ALL);
  const boardRef = useRef<HTMLDivElement>(null);
  const scrollNonce = useRef(0);
  const { speech, picture } = splitFindingsBySource(findings);

  if (trackedJobId !== jobId) {
    setTrackedJobId(jobId);
    if (scrollRequest !== null) setScrollRequest(null);
    if (speechFilter !== FILTER_ALL) setSpeechFilter(FILTER_ALL);
    if (pictureFilter !== FILTER_ALL) setPictureFilter(FILTER_ALL);
  }

  useEffect(() => {
    if (!scrollRequest) return undefined;
    let cancelled = false;
    const run = () => {
      if (cancelled || !boardRef.current) return;
      const row = lastMatchingRow(boardRef.current.querySelectorAll("[data-row-key]"), scrollRequest.key);
      row?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    };
    run();
    const frame = window.requestAnimationFrame(run);
    return () => {
      cancelled = true;
      window.cancelAnimationFrame(frame);
    };
  }, [scrollRequest]);

  const onOpenRef = useRef(onOpen);
  onOpenRef.current = onOpen;

  useImperativeHandle(
    ref,
    () => ({
      reveal(finding: Finding) {
        const speechHit = finding.来源 === SPEECH_SOURCE;
        const current = speechHit ? speechFilter : pictureFilter;
        if (current !== FILTER_ALL && canonicalCategory(current) !== canonicalCategory(finding.类别)) {
          if (speechHit) setSpeechFilter(FILTER_ALL);
          else setPictureFilter(FILTER_ALL);
        }
        scrollNonce.current += 1;
        setScrollRequest({ key: findingKey(finding), nonce: scrollNonce.current });
        onOpenRef.current(finding);
      },
    }),
    [pictureFilter, speechFilter],
  );

  return (
    <div className="findings-board" ref={boardRef}>
      <FindingColumn
        title="口播原文"
        kind="speech"
        findings={speech}
        filter={speechFilter}
        running={running}
        activeKey={activeKey}
        onOpen={onOpen}
        onFilter={setSpeechFilter}
      />
      <FindingColumn
        title="画面文字"
        kind="picture"
        findings={picture}
        filter={pictureFilter}
        running={running}
        activeKey={activeKey}
        onOpen={onOpen}
        onFilter={setPictureFilter}
      />
    </div>
  );
});
