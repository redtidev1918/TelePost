import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { AppRoot } from '@telegram-apps/telegram-ui';
import { ReviewEditPage } from '../pages/ReviewEdit/ReviewEditPage';
import * as api from '../api/reviews';

const snapshot: api.EditorialSnapshot = {
  title: '原稿标题', note: '', tags: '#example', link: '',
  spoiler: false, media_order: [], removed: [],
};
const draft: api.EditorialRevision = {
  id: 9, review_id: 7, revision_number: 1, version: 3, status: 'draft',
  severity: 'minor', summary: '', change_set: {}, base_snapshot: snapshot,
  edited_snapshot: snapshot, editor_display: '', created_at: 1, updated_at: 1,
  finalized_at: null, published_at: null, published_message_id: null,
  published_snapshot: snapshot,
};

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(api, 'fetchReview').mockResolvedValue({
    id: 7, status: 'pending', title: snapshot.title, note: '', tags: [], link: '',
    anonymous: false, spoiler: false, submitter_name: null, submitter_id: null,
    source_label: null, source_ref: null, scheduled_at: null, source: 'chat',
    target_id: '', media: [], created_at: '', updated_at: '', error: '',
  });
  vi.spyOn(api, 'fetchEditorialRevisions').mockResolvedValue({ revisions: [draft] });
});

function renderEdit() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AppRoot appearance="light">
        <MemoryRouter initialEntries={['/review/7/edit']}>
          <Routes><Route path="/review/:id/edit" element={<ReviewEditPage />} /></Routes>
        </MemoryRouter>
      </AppRoot>
    </QueryClientProvider>,
  );
  return client;
}

it('previews unsaved changes without writing, then finalizes the saved form version', async () => {
  const preview = vi.spyOn(api, 'previewEditorialRevision').mockResolvedValue({ caption: '<b>新标题</b>' });
  const save = vi.spyOn(api, 'updateEditorialRevision').mockResolvedValue({
    ...draft, version: 4, edited_snapshot: { ...snapshot, title: '新标题' },
  });
  const finalize = vi.spyOn(api, 'finalizeEditorialRevision').mockResolvedValue({
    ...draft, status: 'finalized', version: 5, edited_snapshot: { ...snapshot, title: '新标题' },
  });
  renderEdit();
  const user = userEvent.setup();
  const title = await screen.findByDisplayValue('原稿标题');
  await user.clear(title);
  await user.type(title, '新标题');
  await user.click(screen.getByTestId('preview'));
  expect(await screen.findByTestId('edit-preview')).toHaveTextContent('新标题');
  expect(preview).toHaveBeenCalledWith('7', 9, expect.objectContaining({ title: '新标题' }));
  expect(save).not.toHaveBeenCalled();
  await user.click(screen.getByTestId('finalize'));
  expect(await screen.findByText('已定稿，可以发布此版本')).toBeVisible();
  expect(save).toHaveBeenCalledWith('7', 9, expect.objectContaining({ title: '新标题', expected_version: 3 }));
  expect(finalize).toHaveBeenCalledWith('7', 9, 4);
  expect(screen.getByTestId('publish-revision')).toBeEnabled();
});

it('keeps the form version for conflict checks after another reviewer saves', async () => {
  const update = vi.spyOn(api, 'updateEditorialRevision').mockRejectedValue(new Error('revision conflict'));
  const finalize = vi.spyOn(api, 'finalizeEditorialRevision');
  const client = renderEdit();
  const user = userEvent.setup();
  const title = await screen.findByDisplayValue('原稿标题');
  await user.clear(title);
  await user.type(title, '本地修改');
  vi.mocked(api.fetchEditorialRevisions).mockResolvedValue({
    revisions: [{ ...draft, version: 4, edited_snapshot: { ...snapshot, title: '其他人的修改' } }],
  });
  await client.invalidateQueries({ queryKey: ['review-revisions', '7'] });
  await user.click(screen.getByTestId('finalize'));
  expect(await screen.findByTestId('edit-message')).toHaveTextContent('revision conflict');
  expect(update).toHaveBeenCalledWith('7', 9, expect.objectContaining({ expected_version: 3, title: '本地修改' }));
  expect(finalize).not.toHaveBeenCalled();
});
