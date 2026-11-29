import { describe, expect, it, vi, beforeEach } from 'vitest';
import { cleanup, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { AppRoot } from '@telegram-apps/telegram-ui';
import { MySubmissionsPage } from '../pages/MySubmissions/MySubmissionsPage';
import { SubmissionDetailPage } from '../pages/SubmissionDetail/SubmissionDetailPage';
import * as me from '../api/me';
import * as reviewsApi from '../api/reviews';

function chainItem(
  submissionId: string,
  overrides: Partial<me.LogicalSubmission> = {},
): me.LogicalSubmission {
  return {
    submission_id: submissionId,
    review_chain_id: submissionId,
    current_review_id: 3,
    status: 'in_review',
    title: '我的标题',
    tags: ['#tag'],
    media_count: 2,
    document_count: 0,
    spoiler: false,
    created_at: 100,
    updated_at: 300,
    generation: 2,
    refetch_count: 2,
    ...overrides,
  };
}

function renderPage(items: me.LogicalSubmission[], direct: me.OwnDirectPublication[] = []) {
  vi.spyOn(me, 'fetchMySubmissions').mockResolvedValue({
    items,
    next_cursor: null,
  });
  vi.spyOn(me, 'fetchMyDirectPublications').mockResolvedValue({ items: direct, next_cursor: null });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AppRoot>
        <MemoryRouter initialEntries={['/mine']}>
          <MySubmissionsPage />
        </MemoryRouter>
      </AppRoot>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.restoreAllMocks();
});

describe('MySubmissionsPage (logical submissions)', () => {
  it('shows direct channel publications even when the user has no review history', async () => {
    renderPage([], [{
      message_id: 81, title: '测试直发稿', published_at: 100,
      channel_url: 'https://t.me/example_channel/81',
    }]);
    const row = await screen.findByTestId('mine-direct-item');
    expect(row).toHaveTextContent('测试直发稿');
    expect(screen.getByTestId('mine-direct-channel-81')).toBeInTheDocument();
    expect(screen.queryByText('还没有投稿')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mine-clear-history')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('filter-active'));
    expect(screen.queryByTestId('mine-direct-item')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('filter-done'));
    expect(screen.getByTestId('mine-direct-item')).toBeInTheDocument();
  });

  it('renders ONE row per chain head, not per generation', async () => {
    renderPage([chainItem('chain-1')]);
    const rows = await screen.findAllByTestId('mine-item');
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain('我的标题');
    expect(rows[0].textContent).toContain('审核中');
    // Generation metadata is user friendly: refetch collapsed into one item.
    expect(rows[0].textContent).toContain('已重抓/换图 2 次');
    expect(rows[0].textContent).toContain('2 个文件');
    // No raw review id shown in the list.
    expect(rows[0].textContent).not.toContain('review-');
  });

  it('refreshes a submission published from another surface while the page stays open', async () => {
    renderPage([chainItem('chain-1')]);
    expect(await screen.findByText('审核中')).toBeInTheDocument();
    vi.mocked(me.fetchMySubmissions).mockResolvedValue({
      items: [chainItem('chain-1', { status: 'published' })], next_cursor: null,
    });
    await waitFor(() => expect(screen.getByText('已发布')).toBeInTheDocument(), { timeout: 8000 });
    expect(screen.queryByText('审核中')).toBeNull();
  }, 10000);

  it('collapses an A→B→C refetch chain into a single item', async () => {
    renderPage([chainItem('chain-1')]);
    const rows = await screen.findAllByTestId('mine-item');
    expect(rows).toHaveLength(1);
  });

  it('filters by status groups', async () => {
    renderPage([
      chainItem('chain-a', { status: 'in_review', title: '进行中的' }),
      chainItem('chain-b', { status: 'published', title: '已发布的' }),
      chainItem('chain-c', { status: 'rejected', title: '被拒的' }),
    ]);
    await screen.findAllByTestId('mine-item');

    fireEvent.click(screen.getByTestId('filter-active'));
    await waitFor(() => {
      const active = screen.getAllByTestId('mine-item');
      expect(active).toHaveLength(1);
      expect(active[0].textContent).toContain('进行中的');
    });

    fireEvent.click(screen.getByTestId('filter-done'));
    await waitFor(() => {
      const done = screen.getAllByTestId('mine-item');
      expect(done).toHaveLength(1);
      expect(done[0].textContent).toContain('已发布的');
    });

    fireEvent.click(screen.getByTestId('filter-other'));
    await waitFor(() => {
      const other = screen.getAllByTestId('mine-item');
      expect(other).toHaveLength(1);
      expect(other[0].textContent).toContain('被拒的');
    });
  });

  it('clears finished history after confirmation', async () => {
    renderPage([
      chainItem('chain-active', { status: 'in_review' }),
      chainItem('chain-done', { status: 'published' }),
    ]);
    await screen.findAllByTestId('mine-item');
    const clearAll = vi.spyOn(me, 'deleteAllMySubmissions')
      .mockResolvedValue({ hidden: 1 });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    fireEvent.click(screen.getByTestId('mine-clear-history'));
    await waitFor(() => expect(clearAll).toHaveBeenCalled());
  });

  it('renders every user-facing status label', async () => {
    const labels = [
      'preparing', 'in_review', 'publishing', 'published', 'rejected',
      'failed', 'expired',
    ];
    for (const status of labels) {
      renderPage([chainItem(`chain-${status}`, { status, title: status })]);
      const row = await screen.findAllByTestId('mine-item');
      expect(row).toHaveLength(1);
      cleanup();
    }
  });
});

describe('SubmissionDetailPage channel entry', () => {
  function renderDetail(detail: me.LogicalSubmissionDetail) {
    vi.spyOn(me, 'fetchMySubmission').mockResolvedValue(detail);
    vi.spyOn(reviewsApi, 'fetchEditorialHistory').mockRejectedValue(
      new Error('no history'),
    );
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={qc}>
        <AppRoot>
          <MemoryRouter initialEntries={['/mine/chain-1']}>
            <Routes>
              <Route path="/mine/:id" element={<SubmissionDetailPage />} />
            </Routes>
          </MemoryRouter>
        </AppRoot>
      </QueryClientProvider>,
    );
  }

  function detail(overrides: Partial<me.LogicalSubmissionDetail> = {}): me.LogicalSubmissionDetail {
    return {
      ...chainItem('chain-1'),
      status: 'published',
      note: '',
      link: 'https://pixiv.example/1',
      media: [],
      ...overrides,
    };
  }

  it('shows the channel link for a published submission', async () => {
    renderDetail(detail({ channel_url: 'https://t.me/some_channel/77' }));
    const link = await screen.findByTestId('submission-channel-link');
    expect(link.textContent).toContain('在频道中查看');
  });

  it('keeps the source link row without a channel entry when unpublished', async () => {
    renderDetail(detail({ status: 'rejected', channel_url: undefined }));
    expect(await screen.findByText('https://pixiv.example/1')).toBeTruthy();
    expect(screen.queryByTestId('submission-channel-link')).toBeNull();
  });
});
