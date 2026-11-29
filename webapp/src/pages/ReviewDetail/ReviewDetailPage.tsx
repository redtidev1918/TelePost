import { ChannelPostButton } from '../../components/ChannelPostButton';
import { invalidateReview } from '../../lib/invalidateReview';
import { tr } from "../../lib/i18n";
import { useTranslation } from 'react-i18next';
import { useState } from 'react';
import { Button, Chip, Spinner, Textarea } from '@telegram-apps/telegram-ui';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useParams } from 'react-router-dom';
import { useBotNavigate } from '../../lib/useBotNavigate';
import {
  approveReview,
  fetchRefetchAttempt,
  fetchReview,
  rejectReview,
  requestRefetch,
  setSpoiler,
  RefetchAttempt,
} from '../../api/reviews';
import { SubmissionMedia } from '../../components/SubmissionMedia';
import { ApiError, isUnavailableResource } from '../../api/client';
import { useBackButton } from '../../lib/useBackButton';
import { PageHeader } from '../../components/ui/PageHeader';
import { PageSection } from '../../components/ui/PageSection';
import { StatusBadge, StatusTone } from '../../components/ui/StatusBadge';
import { ActionBar } from '../../components/ui/ActionBar';
import { EmptyState } from '../../components/ui/EmptyState';
import { ReviewRefreshError } from '../../components/ui/ReviewRefreshError';

/**
 * ReviewDetail (§30-§36, §review-detail-ux).
 *
 * One dominant decision (通过并发布), one secondary row, and one destructive
 * area — so the reviewer never faces a five-button toolbox on a phone.
 * Approve is irreversible-ish and high impact, so it is always the single
 * primary action with a warning underneath; reject asks for a reason inside its
 * own section instead of squeezing every button into extra rows.
 *
 * Refetch internals (task id, generation, lineage) are one tap away in a
 * collapsed details panel — the reviewer sees the human stage first.
 */

const STATUS_LABELS = (): Record<string, string> => ({
  pending: tr("待审核"),
  publishing: tr("发布中"),
  published: tr("已发布"),
  failed: tr("失败（可重试）"),
  rejected: tr("已拒绝"),
  expired: tr("已过期"),
  superseded: tr("已被替换"),
});

const STATUS_TONES: Record<string, StatusTone> = {
  pending: 'progress',
  publishing: 'progress',
  published: 'good',
  failed: 'bad',
  rejected: 'bad',
};

const REFETCH_LABELS = (): Record<string, string> => ({
  requested: tr("正在重抓"),
  admitted: tr("正在重抓"),
  running: tr("正在重抓"),
  searching: tr("正在重抓：搜索候选"),
  filtering: tr("正在重抓：筛选候选"),
  candidate_found: tr("正在重抓：候选已就绪"),
  replaced: tr("已找到新的候选"),
  no_alternative: tr("没有新的可替换作品"),
  no_candidate: tr("没有新的可替换作品"),
  timeout: tr("重抓超时（当前稿件不变）"),
  cancelled: tr("当前稿件已过期"),
  failed: tr("重抓失败"),
  obsolete: tr("当前稿件已过期"),
});

/** Canonical + legacy active states: the button must stay disabled while the
 * job runs, whichever vocabulary the server reports (§refetch-lifecycle). */
const ACTIVE_REFETCH_STATES = new Set([
  'requested',
  'admitted',
  'running',
  'searching',
  'filtering',
  'candidate_found',
]);

/** Elapsed wait, rendered the same way the review card renders it. */
function formatElapsed(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(total / 60);
  if (minutes < 1) return tr("{{p0}} 秒", {p0: total});
  return tr("{{p0}} 分 {{p1}} 秒", {p0: minutes, p1: total % 60});
}

export function ReviewDetailPage() {
  const { id } = useParams<{ id: string }>();
  return <ReviewDetail key={id} id={id!} />;
}

function ReviewDetail({ id }: { id: string }) {
  useTranslation();
  const navigate = useBotNavigate();
  const queryClient = useQueryClient();
  useBackButton('/review');
  const [rejectOpen, setRejectOpen] = useState(false);
  const [rejectReason, setRejectReason] = useState('');

  const review = useQuery({
    queryKey: ['review', id],
    queryFn: () => fetchReview(id!),
    refetchInterval: 5_000,
  });
  const refetchState = useQuery({
    queryKey: ['review-refetch', id],
    queryFn: () => fetchRefetchAttempt(id!),
    refetchInterval: 8_000,
    refetchIntervalInBackground: true,
  });

  const invalidate = () => invalidateReview(queryClient);

  const approve = useMutation({
    mutationFn: () => approveReview(id!),
    onSettled: invalidate,
    onSuccess: () => {
      window.Telegram?.WebApp?.HapticFeedback?.notificationOccurred('success');
    },
    onError: () => {
      window.Telegram?.WebApp?.HapticFeedback?.notificationOccurred('error');
    },
  });
  const reject = useMutation({
    mutationFn: () => rejectReview(id!, rejectReason.trim() || undefined),
    onSettled: invalidate,
    onSuccess: () => {
      setRejectOpen(false);
    },
    onError: () => undefined,
  });
  const spoiler = useMutation({
    mutationFn: (value: boolean) => setSpoiler(id!, value),
    onSettled: invalidate,
  });
  const refetch = useMutation({
    mutationFn: () => requestRefetch(id!),
    onSettled: invalidate,
    onError: () => undefined,
  });

  const errorMessage = (error: unknown) =>
    error instanceof ApiError ? error.message : (error as Error).message;
  const mutationError =
    (approve.isError && errorMessage(approve.error)) ||
    (reject.isError && errorMessage(reject.error)) ||
    (refetch.isError && errorMessage(refetch.error)) ||
    (spoiler.isError && errorMessage(spoiler.error)) ||
    null;

  if (review.isLoading) {
    return (
      <div className="page-loading">
        <Spinner size="m" />
      </div>
    );
  }
  if (!review.data || isUnavailableResource(review.error)) {
    return (
      <div className="stack">
        <PageHeader title={tr("审核")} />
        <EmptyState
          title={review.isError ? errorMessage(review.error) : tr("未找到该审核")}
          hint={tr("它可能已经被处理，或不在当前 bot 的范围内。")}
          action={<Button onClick={() => void review.refetch()}>{tr("重试")}</Button>}
        />
      </div>
    );
  }
  const item = review.data;
  const attempt: RefetchAttempt | null | undefined = refetchState.data?.attempt;
  // Canonical vocabulary when the server reports it, legacy otherwise, so an old
  // bot/AI client keeps working (§refetch-lifecycle, to_legacy on the wire).
  const refetchStateName = attempt ? (attempt.canonical_state || attempt.state) : '';
  const refetchActive = ACTIVE_REFETCH_STATES.has(refetchStateName);
  const refetchFailed = refetchStateName === 'failed' || refetchStateName === 'timeout';
  const refetchLabel =
    REFETCH_LABELS()[refetchStateName] || attempt?.label || refetchStateName;
  const actionable = item.status === 'pending' || item.status === 'failed';
  const actionsDisabled = review.isError ||
    approve.isPending || reject.isPending || spoiler.isPending || refetch.isPending;

  return (
    <div className="stack">
      <PageHeader
        title={item.title || tr("（无标题）")}
        subtitle={tr("审核 #{{p0}}", {p0: item.id})}
      />
      <ChannelPostButton url={item.channel_url} testId="review-channel" />
      {review.isError && <ReviewRefreshError error={review.error} retry={() => void review.refetch()} />}

      <div className="card">
        <div className="card__row card__row--static">
          <div className="card__row-meta">{tr("状态")}</div>
          <div className="card__row-foot">
            <StatusBadge tone={STATUS_TONES[item.status] ?? 'neutral'}>
              {STATUS_LABELS()[item.status] || item.status}
            </StatusBadge>
          </div>
        </div>
        {item.tags.length > 0 && (
          <div className="card__row card__row--static">
            <div className="tag-list" style={{ marginTop: 0 }}>
              {item.tags.map((tag) => (
                <Chip key={tag}>{tag}</Chip>
              ))}
            </div>
          </div>
        )}
        {item.note && (
          <div className="card__row card__row--static">
            <div className="card__row-meta">{tr("备注")}</div>
            <div className="card__row-title">{item.note}</div>
          </div>
        )}
        {item.link && (
          <div className="card__row card__row--static">
            <div className="card__row-meta">{tr("来源链接")}</div>
            <a href={item.link} target="_blank" rel="noopener noreferrer" style={{ overflowWrap: 'anywhere' }}>
              {item.link}
            </a>
          </div>
        )}
        {item.source_label && (
          <div className="card__row card__row--static">
            <div className="card__row-meta">{tr("来源")}</div>
            <div className="card__row-title">{item.source_label}</div>
          </div>
        )}
        <div className="card__row card__row--static">
          <div className="card__row-meta">{tr("剧透")}</div>
          <div className="card__row-foot">
            <StatusBadge tone={item.spoiler ? 'warn' : 'neutral'}>
              {item.spoiler ? tr("开启") : tr("关闭")}
            </StatusBadge>
          </div>
        </div>
      </div>

      {item.media.map((attachment) => (
        <SubmissionMedia key={attachment.index}
          path={`/reviews/${item.id}/media/${attachment.index}`} attachment={attachment} />
      ))}

      {/* Refetch state (§35-§36, §refetch-lifecycle): the human stage first. */}
      {refetchState.data && attempt && (
        <PageSection title={tr("重抓")}>
          <div className="card">
            <div className="card__row card__row--static">
              <div className="card__row-title">{refetchLabel}</div>
              {attempt.progress && refetchActive && (
                <div className="card__row-meta">
                  {tr("已等待 ")}{formatElapsed(attempt.progress.elapsed_seconds)}
                </div>
              )}
              {refetchFailed && attempt.failure_code && (
                <div className="card__row-meta">{attempt.failure_code}</div>
              )}
              {attempt.terminal_reason && (
                <div className="card__row-meta">{attempt.terminal_reason}</div>
              )}
            </div>
            <details className="details-panel">
              <summary>{tr("任务详情")}</summary>
              <div style={{ padding: '0 14px 12px' }}>
                {(attempt.progress?.task_id || attempt.task_id) && (
                  <>
                    <div className="card__row-meta">{tr("任务ID")}</div>
                    <div className="card__row-meta">
                      {attempt.progress?.task_id || attempt.task_id}
                    </div>
                  </>
                )}
                <div className="card__row-meta">Generation</div>
                <div className="card__row-meta">{attempt.generation}</div>
                {refetchState.data.lineage.length > 1 && (
                  <>
                    <div className="card__row-meta">{tr("候选历史")}</div>
                    <div className="card__row-meta">
                      {refetchState.data.lineage
                        .map((l) => `G${l.generation}:${l.candidate_id}`)
                        .join(' → ')}
                    </div>
                  </>
                )}
              </div>
            </details>
          </div>
        </PageSection>
      )}

      {mutationError && <div className="error-box" role="alert">{mutationError}</div>}

      {/* Reviewer mutations (§30-§35) — all server-side RBAC, no blind retry */}
      {actionable && (
        <>
          <ActionBar
            primary={
              <Button
                size="l"
                stretched
                loading={approve.isPending}
                disabled={actionsDisabled}
                data-testid="approve"
                onClick={() => approve.mutate()}
              >
                {tr("通过并发布")}</Button>
            }
            secondary={
              <>
                {item.status === 'pending' && <Button
                  size="m"
                  mode="bezeled"
                  data-testid="edit-before-publish"
                  disabled={actionsDisabled}
                  onClick={() => navigate(`/review/${item.id}/edit`)}
                >
                  {tr("编辑后发布")}</Button>}
                {item.status === 'pending' && <Button
                  size="m"
                  mode="bezeled"
                  loading={refetch.isPending}
                  disabled={actionsDisabled || !refetchState.data || refetchState.isError || refetchActive}
                  onClick={() => refetch.mutate()}
                >
                  {tr("重抓")}</Button>}
                <Button
                  size="m"
                  mode="bezeled"
                  disabled={actionsDisabled}
                  aria-pressed={item.spoiler}
                  onClick={() => spoiler.mutate(!item.spoiler)}
                >
                  {tr("剧透")}</Button>
              </>
            }
            note={tr("通过/拒绝后不可撤销；并发操作以服务端先到者为准。")}
          />

          <PageSection title={tr("不通过")}>
            {rejectOpen ? (
              <div className="stack">
                <Textarea
                  placeholder={tr("拒绝原因（可选，仅审核记录）")}
                  value={rejectReason}
                  onChange={(e) => setRejectReason(e.target.value)}
                />
                <ActionBar
                  primary={
                    <Button
                      mode="outline"
                      stretched
                      loading={reject.isPending}
                      disabled={actionsDisabled}
                      style={{ color: 'var(--tgui--destructive_text_color)' }}
                      data-testid="reject-confirm"
                      onClick={() => reject.mutate()}
                    >
                      {tr("确认拒绝")}</Button>
                  }
                  secondary={
                    <Button
                      mode="plain"
                      stretched
                      disabled={reject.isPending}
                      data-testid="reject-cancel"
                      onClick={() => setRejectOpen(false)}
                    >
                      {tr("取消")}</Button>
                  }
                />
              </div>
            ) : (
              <Button
                mode="outline"
                stretched
                disabled={actionsDisabled}
                style={{ color: 'var(--tgui--destructive_text_color)' }}
                data-testid="reject"
                onClick={() => setRejectOpen(true)}
              >
                {tr("拒绝")}</Button>
            )}
          </PageSection>
        </>
      )}
    </div>
  );
}
