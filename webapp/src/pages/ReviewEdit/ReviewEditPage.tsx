import { invalidateReview } from '../../lib/invalidateReview';
import { tr } from "../../lib/i18n";
import { useTranslation } from 'react-i18next';
import { useEffect, useMemo, useState } from 'react';
import {
  Button,
  Chip,
  Input,
  Spinner,
  Switch,
  Textarea,
} from '@telegram-apps/telegram-ui';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useParams } from 'react-router-dom';
import { useBotNavigate } from '../../lib/useBotNavigate';
import {
  EditorialChangeSet,
  EditorialPatch,
  EditorialRevision,
  createEditorialRevision,
  fetchEditorialRevisions,
  fetchReview,
  finalizeEditorialRevision,
  previewEditorialRevision,
  publishReview,
  updateEditorialRevision,
} from '../../api/reviews';
import { SubmissionMedia } from '../../components/SubmissionMedia';
import { ApiError } from '../../api/client';
import { useBackButton } from '../../lib/useBackButton';
import { PageHeader } from '../../components/ui/PageHeader';
import { PageSection } from '../../components/ui/PageSection';
import { StatusBadge } from '../../components/ui/StatusBadge';
import { ActionBar } from '../../components/ui/ActionBar';
import { EmptyState } from '../../components/ui/EmptyState';

/**
 * Reviewer "编辑后发布" (§editorial, §review-edit-ux).
 *
 * The reviewer edits a REVISION: the original submission row is never mutated,
 * media reorder/removal only builds a publication subset (originals are kept),
 * edits are server-validated and CAS-protected (a stale save is a 409), and
 * only a FINALIZED revision may be published. The caption preview always comes
 * from the server formatter — never re-implemented here.
 *
 * Presentation: content → media → change summary → pre-publish warning → one
 * action bar. 发布此版本 is the only dominant final action, and it stays
 * disabled until the revision is finalized.
 */
export function ReviewEditPage() {
  const { id } = useParams<{ id: string }>();
  return <ReviewEdit key={id} id={id!} />;
}

function ReviewEdit({ id }: { id: string }) {
  useTranslation();
  const navigate = useBotNavigate();
  const queryClient = useQueryClient();
  useBackButton(`/review/${id}`);

  const review = useQuery({
    queryKey: ['review', id],
    queryFn: () => fetchReview(id),
    refetchInterval: 5_000,
  });
  const revisions = useQuery({
    queryKey: ['review-revisions', id],
    queryFn: () => fetchEditorialRevisions(id!),
  });

  const [revisionId, setRevisionId] = useState<number | null>(null);
  const [baseVersion, setBaseVersion] = useState<number | null>(null);
  const [title, setTitle] = useState('');
  const [note, setNote] = useState('');
  const [tags, setTags] = useState('');
  const [link, setLink] = useState('');
  const [spoiler, setSpoiler] = useState(false);
  const [order, setOrder] = useState<number[]>([]);
  const [removed, setRemoved] = useState<number[]>([]);
  const [severity, setSeverity] = useState<'minor' | 'substantive'>('minor');
  const [preview, setPreview] = useState('');
  const [message, setMessage] = useState<string | null>(null);

  const active: EditorialRevision | undefined = useMemo(() => {
    const list = revisions.data?.revisions || [];
    return list.find((r) => r.id === revisionId) ?? list[list.length - 1];
  }, [revisions.data, revisionId]);

  // Keep edits based on the version that hydrated the form. A background
  // update to the same draft must still be detected by the server's version check.
  useEffect(() => {
    if (!active) return;
    setRevisionId(active.id);
    setBaseVersion(active.version);
    setPreview('');
    const snap = active.edited_snapshot;
    setTitle(snap.title);
    setNote(snap.note);
    setTags(snap.tags);
    setLink(snap.link);
    setSpoiler(snap.spoiler);
    setOrder(snap.media_order);
    setRemoved(snap.removed);
    setSeverity(active.severity);
  }, [active?.id, active?.status]); // eslint-disable-line react-hooks/exhaustive-deps

  const changeSet: EditorialChangeSet = active?.change_set || {};
  const reviewOpen = review.data?.status === 'pending';
  const draftFields = (): Omit<EditorialPatch, 'expected_version'> => ({
    title, note, tags, link, spoiler, media_order: order, removed, severity,
  });
  const storeRevision = (revision: EditorialRevision) => {
    queryClient.setQueryData<{ revisions: EditorialRevision[] }>(['review-revisions', id], (old) => {
      const revisions = old?.revisions ?? [];
      return {
        revisions: revisions.some((entry) => entry.id === revision.id)
          ? revisions.map((entry) => entry.id === revision.id ? revision : entry)
          : [...revisions, revision],
      };
    });
    setBaseVersion(revision.version);
  };
  const saveDraft = async () => {
    const saved = await updateEditorialRevision(id, active!.id, {
      expected_version: baseVersion!,
      ...draftFields(),
    });
    storeRevision(saved);
    return saved;
  };

  const create = useMutation({
    mutationFn: () => createEditorialRevision(id!),
    onSuccess: (rev) => {
      storeRevision(rev);
      setRevisionId(rev.id);
      setMessage(tr("已创建新版本草稿"));
    },
    onError: (error) => setMessage(errorMessage(error)),
  });

  const save = useMutation({
    mutationFn: saveDraft,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['review-revisions', id] });
      setMessage(tr("草稿已保存"));
    },
    onError: (error) => setMessage(errorMessage(error)),
  });

  const finalize = useMutation({
    mutationFn: async () => {
      const saved = await saveDraft();
      return finalizeEditorialRevision(id, saved.id, saved.version);
    },
    onSuccess: (revision) => {
      storeRevision(revision);
      setMessage(tr("已定稿，可以发布此版本"));
    },
    onError: (error) => setMessage(errorMessage(error)),
  });

  const publish = useMutation({
    onSettled: () => invalidateReview(queryClient),
    mutationFn: () => publishReview(id!, active!.id),
    onSuccess: () => {
      window.Telegram?.WebApp?.HapticFeedback?.notificationOccurred('success');
      navigate(`/review/${id}`);
    },
    onError: (error) => setMessage(errorMessage(error)),
  });

  const previewRevision = useMutation({
    mutationFn: () => previewEditorialRevision(id, active!.id,
      active!.status === 'draft' ? draftFields() : undefined),
    onMutate: () => setPreview(''),
    onSuccess: (result) => {
      setPreview(
        new DOMParser().parseFromString(result.caption, 'text/html').body.textContent || '',
      );
      setMessage(null);
    },
    onError: (error) => setMessage(errorMessage(error)),
  });

  const busy = create.isPending || save.isPending || finalize.isPending ||
    publish.isPending || previewRevision.isPending;
  const editable = reviewOpen && active?.status === 'draft' && baseVersion !== null && !busy;

  if (review.isLoading || revisions.isLoading) {
    return (
      <div className="page-loading">
        <Spinner size="m" />
      </div>
    );
  }
  if (review.isError || revisions.isError || !review.data) {
    const error = review.error || revisions.error;
    return (
      <div className="stack">
        <PageHeader title={tr("编辑后发布")} />
        <EmptyState title={tr("暂时无法加载审核编辑页")} hint={error?.message}
          action={<Button onClick={() => void Promise.all([review.refetch(), revisions.refetch()])}>
            {tr("重试")}
          </Button>} />
      </div>
    );
  }
  const item = review.data;
  const media = item.media || [];

  const move = (index: number, delta: number) => {
    const next = [...order];
    const at = next.indexOf(index);
    const to = at + delta;
    if (at < 0 || to < 0 || to >= next.length) return;
    [next[at], next[to]] = [next[to], next[at]];
    setOrder(next);
  };
  const toggleRemoved = (index: number) => {
    setRemoved((current) =>
      current.includes(index) ? current.filter((i) => i !== index) : [...current, index],
    );
  };

  if (!active) {
    return (
      <div className="stack">
        <PageHeader title={tr("编辑后发布")} subtitle={tr("审核 #{{p0}}", {p0: item.id})} />
        {message && <div className="error-box" role="alert">{message}</div>}
        <EmptyState
          title={tr("还没有编辑版本")}
          hint={tr("创建一个版本后即可修改标题、标签、简介和附件顺序，原稿不会被删除。")}
          action={
            <Button
              stretched
              loading={create.isPending}
              disabled={busy || !reviewOpen}
              data-testid="create-revision"
              onClick={() => create.mutate()}
            >
              {tr("开始编辑（创建版本 1）")}</Button>
          }
        />
      </div>
    );
  }

  return (
    <div className="stack">
      <PageHeader
        title={tr("编辑后发布")}
        subtitle={tr("审核 #{{p0}} · {{p1}}", {p0: item.id, p1: item.title || '（无标题）'})}
      />

      <div className="card">
        <div className="card__row card__row--static">
          <div className="card__row-meta">{tr("当前版本")}</div>
          <div className="card__row-foot">
            <StatusBadge tone={active.status === 'finalized' ? 'good' : 'progress'}>
              {tr("版本 ")}{active.revision_number} · {({
                draft: tr("草稿"),
                finalized: tr("已定稿"),
                published: tr("已发布"),
                superseded: tr("已被替换"),
              })[active.status]}
            </StatusBadge>
          </div>
        </div>
      </div>

      {/* 内容 */}
      <PageSection title={tr("内容")}>
        <div className="stack">
          <div className="field">
            <Input placeholder={tr("标题")} value={title} disabled={!editable}
              onChange={(e) => setTitle(e.target.value)} />
          </div>
          <div className="field">
            <Input
              placeholder={tr("标签（空格 / 英文逗号 / 中文逗号分隔）")}
              value={tags} disabled={!editable}
              onChange={(e) => setTags(e.target.value)}
            />
          </div>
          <div className="field">
            <Textarea placeholder={tr("简介")} value={note} disabled={!editable}
              onChange={(e) => setNote(e.target.value)} />
          </div>
          <div className="field">
            <Input placeholder={tr("来源链接")} value={link} disabled={!editable}
              onChange={(e) => setLink(e.target.value)} />
          </div>
          <div className="card">
            <div className="card__row card__row--static">
              <div className="card__row-title">{tr("剧透")}</div>
              <div className="card__row-meta">{spoiler ? tr("发布为剧透") : tr("正常发布")}</div>
              <div className="card__row-foot">
                <Switch checked={spoiler} disabled={!editable}
                  onChange={(e) => setSpoiler(e.target.checked)} />
              </div>
            </div>
            <div className="card__row card__row--static">
              <div className="card__row-title">{tr("标记为实质修改")}</div>
              <div className="card__row-meta">
                {severity === 'substantive' ? tr("实质修改：将提示确认") : tr("轻微修改")}
              </div>
              <div className="card__row-foot">
                <Switch checked={severity === 'substantive'} disabled={!editable}
                  onChange={(e) => setSeverity(e.target.checked ? 'substantive' : 'minor')} />
              </div>
            </div>
          </div>
        </div>
      </PageSection>

      {/* 媒体 */}
      <PageSection title={tr("媒体（排序 / 移除，原稿不会被删除）")}>
        <div className="stack">
          {order.map((index, position) => {
            const attachment = media.find((m) => m.index === index);
            if (!attachment) return null;
            const isRemoved = removed.includes(index);
            return (
              <div key={index} data-testid={`edit-media-${index}`}
                style={{ opacity: isRemoved ? 0.45 : 1 }}>
                <div className="card">
                  <div className="card__row card__row--static">
                    <div className="card__row-title">#{position + 1}</div>
                    <div className="card__row-meta">
                      {isRemoved ? tr("本次发布已移除（原稿保留）") : attachment.filename || tr("附件 {{p0}}", {p0: index + 1})}
                    </div>
                    <div className="card__row-foot">
                      <Button size="s" mode="outline" disabled={!editable || position === 0}
                        data-testid={`move-up-${index}`} onClick={() => move(index, -1)}>{tr("上移")}</Button>
                      <Button size="s" mode="outline"
                        disabled={!editable || position === order.length - 1}
                        data-testid={`move-down-${index}`} onClick={() => move(index, 1)}>{tr("下移")}</Button>
                      <Button size="s" mode="outline" disabled={!editable}
                        data-testid={`toggle-remove-${index}`} onClick={() => toggleRemoved(index)}>
                        {isRemoved ? tr("恢复") : tr("移除")}
                      </Button>
                    </div>
                  </div>
                </div>
                <SubmissionMedia path={`/reviews/${item.id}/media/${index}`}
                  attachment={attachment} />
              </div>
            );
          })}
        </div>
      </PageSection>

      {/* 修改摘要 */}
      <PageSection title={tr("修改摘要（服务端生成）")}>
        <div className="card">
          <div className="card__row card__row--static" data-testid="change-summary">
            <div className="card__row-title">
              {Object.keys(changeSet).length ? tr("已修改字段") : tr("尚无修改")}
            </div>
            {active.summary && <div className="card__row-meta">{active.summary}</div>}
            <div className="tag-list">
              {changeSet.title && <Chip>{tr("标题")}</Chip>}
              {changeSet.note && <Chip>{tr("简介")}</Chip>}
              {changeSet.tags && <Chip>{tr("标签")}</Chip>}
              {changeSet.link && <Chip>{tr("链接")}</Chip>}
              {changeSet.spoiler && <Chip>{tr("剧透")}</Chip>}
              {changeSet.media?.reordered && <Chip>{tr("顺序")}</Chip>}
              {!!changeSet.media?.removed?.length && <Chip>{tr("移除附件")}</Chip>}
            </div>
          </div>
        </div>
      </PageSection>

      {/* 发布前警告 */}
      {severity === 'substantive' && (
        <div className="error-box" data-testid="substantive-warning">
          {tr("此修改可能改变投稿原意，请确认后发布。")}</div>
      )}
      {message && <div className="error-box" data-testid="edit-message">{message}</div>}

      <ActionBar
        primary={
          <Button
            size="l"
            stretched
            loading={publish.isPending}
            disabled={busy || !reviewOpen || active.status !== 'finalized'}
            data-testid="publish-revision"
            onClick={() => publish.mutate()}
          >
            {tr("发布此版本")}</Button>
        }
        secondary={
          <>
            <Button size="m" mode="outline" loading={save.isPending} disabled={!editable}
              data-testid="save-draft" onClick={() => save.mutate()}>{tr("保存草稿")}</Button>
            <Button size="m" mode="bezeled" data-testid="preview" loading={previewRevision.isPending}
              disabled={busy || baseVersion === null} onClick={() => previewRevision.mutate()}>
              {tr("预览")}</Button>
            <Button size="m" mode="bezeled" loading={finalize.isPending} disabled={!editable}
              data-testid="finalize" onClick={() => finalize.mutate()}>
              {tr("定稿")}</Button>
          </>
        }
        note={active.status === 'finalized' ? undefined : tr("定稿后才能发布此版本。")}
      />

      {preview && (
        <PageSection title={tr("发布效果")}>
          <div data-testid="edit-preview" className="post-detail__note">
            {preview}
          </div>
        </PageSection>
      )}
    </div>
  );
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError && error.status === 409) {
    return tr("此投稿已被其他审核员更新，请刷新后继续编辑。");
  }
  return error instanceof ApiError ? error.message : (error as Error).message;
}
