import { tr } from "../../lib/i18n";
import { useTranslation } from 'react-i18next';
import { useState } from 'react';
import { Button, Spinner } from '@telegram-apps/telegram-ui';
import { useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useBotNavigate } from '../../lib/useBotNavigate';
import {
  canDeleteHistory,
  deleteAllMySubmissions,
  deleteMySubmission,
  fetchMyDirectPublications,
  fetchMySubmissions,
  LogicalSubmission,
  matchesFilter,
  MineFilter,
} from '../../api/me';
import { PageHeader } from '../../components/ui/PageHeader';
import { Segmented } from '../../components/ui/Segmented';
import { StatusBadge, StatusTone } from '../../components/ui/StatusBadge';
import { EmptyState } from '../../components/ui/EmptyState';
import { ChannelPostButton } from '../../components/ChannelPostButton';

/**
 * 我的投稿 (§mine): confirmed direct publications and one row per review chain.
 *
 * Destructive and low-frequency actions (delete a row, clear finished history)
 * live behind overflow controls instead of sitting on every row, but they keep
 * the exact same server semantics: only the owner's own deletable history is
 * ever hidden, and real channel content is never touched.
 */

/** User-facing status text (§38): database states never reach the list. */
const STATUS_LABELS = (): Record<string, string> => ({
  preparing: tr("准备中"),
  in_review: tr("审核中"),
  publishing: tr("发布中"),
  published: tr("已发布"),
  rejected: tr("未通过"),
  failed: tr("处理失败"),
  expired: tr("已过期"),
});

const STATUS_TONES: Record<string, StatusTone> = {
  published: 'good',
  rejected: 'bad',
  failed: 'bad',
  preparing: 'progress',
  in_review: 'progress',
  publishing: 'progress',
};

const FILTERS = (): { value: MineFilter; label: string }[] => ([
  { value: 'all', label: tr("全部") },
  { value: 'active', label: tr("进行中") },
  { value: 'done', label: tr("已完成") },
  { value: 'other', label: tr("其他") },
]);

function formatDay(seconds: number): string {
  if (!seconds) return '';
  const date = new Date(seconds * 1000);
  const today = new Date();
  const time = `${String(date.getHours()).padStart(2, '0')}:${String(
    date.getMinutes(),
  ).padStart(2, '0')}`;
  if (date.toDateString() === today.toDateString()) return tr("今天 {{p0}}", {p0: time});
  return tr("{{p0}}月{{p1}}日 {{p2}}", {p0: date.getMonth() + 1, p1: date.getDate(), p2: time});
}

function SubmissionRow({ item, onOpen }: { item: LogicalSubmission; onOpen: () => void }) {
  useTranslation();
  const [open, setOpen] = useState(false);
  const qc = useQueryClient();
  const del = useMutation({
    mutationFn: () => deleteMySubmission(item.current_review_id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['my-submissions'] }),
  });
  const deletable = canDeleteHistory(item.status);
  const fileCount = item.media_count + item.document_count;

  return (
    <div className="card">
      <div
        className="card__row"
        role="button"
        tabIndex={0}
        data-testid="mine-item"
        onClick={onOpen}
        onKeyDown={(event) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            onOpen();
          }
        }}
      >
        <div className="card__row-title">{item.title || tr("未命名投稿")}</div>
        <div className="card__row-meta">
          {fileCount > 0 ? tr("{{p0}} 个文件 · ", {p0: fileCount}) : ''}
          {formatDay(item.updated_at)}
          {item.refetch_count > 0 ? tr(" · 已重抓/换图 {{p0}} 次", {p0: item.refetch_count}) : ''}
        </div>
        <div className="card__row-foot">
          <StatusBadge tone={STATUS_TONES[item.status] ?? 'neutral'}>
            {STATUS_LABELS()[item.status] || item.status}
          </StatusBadge>
          {deletable ? (
            <Button
              size="s"
              mode="bezeled"
              aria-expanded={open}
              aria-label={tr("更多操作")}
              data-testid={`mine-row-more-${item.current_review_id}`}
              onClick={(event) => {
                event.stopPropagation();
                setOpen((value) => !value);
              }}
            >
              {tr("更多操作")}
            </Button>
          ) : null}
        </div>
      </div>
      {deletable ? (
        <div className={`overflow-panel${open ? ' overflow-panel--open' : ''}`}>
          <div className="card__row card__row--static">
            <Button
              size="s"
              mode="plain"
              stretched
              style={{ color: 'var(--tgui--destructive_text_color)' }}
              loading={del.isPending}
              onClick={() => void del.mutateAsync()}
              data-testid={`mine-delete-${item.current_review_id}`}
            >
              {tr("删除这条记录")}</Button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

export function MySubmissionsPage() {
  useTranslation();
  const navigate = useBotNavigate();
  const qc = useQueryClient();
  const [filter, setFilter] = useState<MineFilter>('all');
  const [moreOpen, setMoreOpen] = useState(false);

  const clearHistory = useMutation({
    mutationFn: () => deleteAllMySubmissions(),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['my-submissions'] }),
  });
  const query = useInfiniteQuery({
    queryKey: ['my-submissions'],
    refetchInterval: 5_000,
    queryFn: ({ pageParam }) => fetchMySubmissions(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });
  const directQuery = useInfiniteQuery({
    queryKey: ['my-direct-publications'],
    refetchInterval: 5_000,
    queryFn: ({ pageParam }) => fetchMyDirectPublications(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });

  if (query.isLoading || directQuery.isLoading) {
    return (
      <div className="page-loading">
        <Spinner size="m" />
      </div>
    );
  }
  const all: LogicalSubmission[] = query.data?.pages.flatMap((p) => p.items) ?? [];
  const direct = directQuery.data?.pages.flatMap((p) => p.items) ?? [];
  const count = all.length + direct.length;
  if (count === 0 && (query.isError || directQuery.isError)) {
    return (
      <div className="stack">
        <PageHeader title={tr("我的投稿")} />
        <EmptyState title={tr("暂时无法加载投稿记录")} hint={(query.error ?? directQuery.error)?.message} />
      </div>
    );
  }

  const items = all.filter((item) => matchesFilter(item.status, filter));
  const showDirect = matchesFilter('published', filter);

  return (
    <div className="stack">
      <PageHeader
        title={tr("我的投稿")}
        subtitle={count > 0 ? tr("共 {{p0}} 条记录", {p0: count}) : undefined}
        action={
          all.length > 0 ? (
            <Button
              size="m"
              mode="bezeled"
              aria-expanded={moreOpen}
              data-testid="mine-more"
              onClick={() => setMoreOpen((value) => !value)}
            >
              {tr("更多")}</Button>
          ) : null
        }
      />

      {count === 0 ? (
        <EmptyState
          title={tr("还没有投稿")}
          hint={tr("发布第一条内容后，这里会保留你的投稿进度和结果。")}
          action={
            <Button size="m" stretched onClick={() => navigate('/submit')}>
              {tr("去投稿")}</Button>
          }
        />
      ) : (
        <>
          <Segmented<MineFilter>
            testId="filter"
            value={filter}
            options={FILTERS()}
            onChange={setFilter}
          />
          {all.length > 0 && <div className={`overflow-panel${moreOpen ? ' overflow-panel--open' : ''}`}>
            <div className="card">
              <div className="card__row card__row--static">
                <Button
                  size="s"
                  mode="plain"
                  stretched
                  style={{ color: 'var(--tgui--destructive_text_color)' }}
                  loading={clearHistory.isPending}
                  data-testid="mine-clear-history"
                  onClick={() => {
                    if (window.confirm(tr("隐藏所有已结束的审核记录？频道内容不受影响。"))) {
                      void clearHistory.mutate();
                    }
                  }}
                >
                  {tr("清理已结束的审核记录")}</Button>
                <div className="mutation-help" style={{ marginTop: 6 }}>
                  {tr("只隐藏你自己的历史记录，不会删除频道里已发布的内容。")}</div>
              </div>
            </div>
          </div>}

          {showDirect && direct.length > 0 && (
            <section className="stack" aria-label={tr("直接发布的投稿")}>
              <h2>{tr("直接发布的投稿")}</h2>
              {direct.map((post) => (
                <div className="card" key={post.message_id} data-testid="mine-direct-item">
                  <div className="card__row card__row--static">
                    <div className="card__row-title">{post.title || tr("未命名投稿")}</div>
                    <div className="card__row-meta">{formatDay(post.published_at)}</div>
                    <div className="card__row-foot"><StatusBadge tone="good">{tr("已发布")}</StatusBadge></div>
                    <ChannelPostButton url={post.channel_url} testId={`mine-direct-channel-${post.message_id}`} />
                  </div>
                </div>
              ))}
              {directQuery.hasNextPage && (
                <Button
                  mode="bezeled"
                  stretched
                  loading={directQuery.isFetchingNextPage}
                  onClick={() => void directQuery.fetchNextPage()}
                >
                  {tr("加载更多直发记录")}
                </Button>
              )}
            </section>
          )}
          {(query.isError || (showDirect && directQuery.isError)) && (
            <EmptyState title={tr("部分投稿记录暂时无法加载")} />
          )}
          {items.length === 0 && !(showDirect && direct.length) && !query.isError && !directQuery.isError && (
            <EmptyState title={tr("该分类下暂无投稿")} />
          )}
          {items.length > 0 && (
            <div className="stack">
              {items.map((item) => (
                <SubmissionRow
                  key={item.review_chain_id || item.submission_id}
                  item={item}
                  onOpen={() => navigate(`/mine/${item.current_review_id}`)}
                />
              ))}
            </div>
          )}

          {query.hasNextPage && filter === 'all' && (
            <Button
              mode="bezeled"
              stretched
              data-testid="load-more"
              loading={query.isFetchingNextPage}
              onClick={() => void query.fetchNextPage()}
            >
              {tr("加载更多")}</Button>
          )}
          {all.length > 0 && <div className="mutation-help">{tr("点击一条记录可以查看详情、重投或编辑记录。")}</div>}
        </>
      )}
    </div>
  );
}
